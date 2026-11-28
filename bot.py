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
GUILD_ID = os.getenv("GUILD_ID")
VOTE_DURATION_SECONDS = 120
STARTING_ELO = 1000
K_FACTOR = 32
MAPS_FILE = os.path.join(os.path.dirname(__file__), "maps.json")
DB_FILE = os.path.join(os.path.dirname(__file__), "elo.db")

intents = discord.Intents.default()
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)


# ---------------------------------------------------------------------------
# Map pools
# ---------------------------------------------------------------------------

def load_maps():
    with open(MAPS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)

MAP_POOLS = load_maps()
DEFAULT_POOL = "default"


def get_pool(name: str):
    if name not in MAP_POOLS:
        raise ValueError(f"No map pool named '{name}'. Available: {', '.join(MAP_POOLS.keys())}")
    return MAP_POOLS[name]


def pick_random_map(pool_name: str) -> dict:
    pool = get_pool(pool_name)
    return random.choice(pool)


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
    app_commands.Choice(name="6v6", value=6),
]


# ---------------------------------------------------------------------------
# ELO database
# ---------------------------------------------------------------------------

def init_db():
    conn = sqlite3.connect(DB_FILE)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS players (
            user_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL,
            elo INTEGER NOT NULL DEFAULT 1000,
            wins INTEGER NOT NULL DEFAULT 0,
            losses INTEGER NOT NULL DEFAULT 0
        )
    """)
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


def update_team_elo(team_a, team_b, team_a_won: bool):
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
        new_elo = max(100, round(p["elo"] + K_FACTOR * (score_a - expected_a)))
        if team_a_won:
            conn.execute("UPDATE players SET elo = ?, wins = wins + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        else:
            conn.execute("UPDATE players SET elo = ?, losses = losses + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        results.append((p["username"], p["elo"], new_elo))
    for p in players_b:
        new_elo = max(100, round(p["elo"] + K_FACTOR * (score_b - expected_b)))
        if not team_a_won:
            conn.execute("UPDATE players SET elo = ?, wins = wins + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        else:
            conn.execute("UPDATE players SET elo = ?, losses = losses + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        results.append((p["username"], p["elo"], new_elo))
    conn.commit()
    conn.close()
    return results


def get_leaderboard(limit: int = 10):
    conn = sqlite3.connect(DB_FILE)
    cur = conn.execute(
        "SELECT username, elo, wins, losses FROM players ORDER BY elo DESC LIMIT ?", (limit,)
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def update_elo_1v1(winner_id, winner_name, loser_id, loser_name):
    w = get_or_create_player(winner_id, winner_name)
    l = get_or_create_player(loser_id, loser_name)
    expected_w = 1 / (1 + 10 ** ((l["elo"] - w["elo"]) / 400))
    new_w = max(100, round(w["elo"] + K_FACTOR * (1 - expected_w)))
    new_l = max(100, round(l["elo"] + K_FACTOR * (0 - (1 - expected_w))))
    conn = sqlite3.connect(DB_FILE)
    conn.execute("UPDATE players SET elo = ?, wins = wins + 1 WHERE user_id = ?", (new_w, winner_id))
    conn.execute("UPDATE players SET elo = ?, losses = losses + 1 WHERE user_id = ?", (new_l, loser_id))
    conn.commit()
    conn.close()
    return (w["elo"], new_w), (l["elo"], new_l)


# ---------------------------------------------------------------------------
# Map vote view (used for open /mapvote command)
# ---------------------------------------------------------------------------

class MapVoteView(discord.ui.View):
    def __init__(self, candidates):
        super().__init__(timeout=VOTE_DURATION_SECONDS)
        self.candidates = candidates
        self.votes = {}
        self.message = None
        self.close_timestamp = int(datetime.now(timezone.utc).timestamp()) + VOTE_DURATION_SECONDS
        for m in candidates:
            self.add_item(MapVoteButton(m["name"]))

    async def register_vote(self, interaction: discord.Interaction, map_name: str):
        self.votes[interaction.user.id] = map_name
        await interaction.response.edit_message(embed=self.build_embed(self.tally_text()), view=self)

    def tally_text(self):
        counts = {m["name"]: 0 for m in self.candidates}
        for v in self.votes.values():
            counts[v] += 1
        return "\n".join(f"**{name}** — {count} vote(s)" for name, count in counts.items())

    def build_embed(self, tally_text, closed=False, winner=None):
        title = "🗺️ Map Vote — CLOSED" if closed else "🗺️ Map Vote — Choose your map!"
        embed = discord.Embed(title=title, color=discord.Color.green() if closed else discord.Color.blurple())
        if closed and winner:
            winner_map = next((m for m in self.candidates if m["name"] == winner), None)
            embed.description = f"**Winner: {winner}**\n\n{tally_text}"
            if winner_map and winner_map.get("image"):
                embed.set_image(url=winner_map["image"])
        else:
            embed.description = f"Voting closes <t:{self.close_timestamp}:R>\n\n{tally_text}"
        return embed

    def resolve_winner(self):
        if self.votes:
            counts = {}
            for v in self.votes.values():
                counts[v] = counts.get(v, 0) + 1
            top = max(counts.values())
            winners = [n for n, c in counts.items() if c == top]
            return random.choice(winners)
        return random.choice(self.candidates)["name"]

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        winner = self.resolve_winner()
        tally = self.tally_text() if self.votes else "No votes — random pick."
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
        await self.view.register_vote(interaction, self.map_name)


# ---------------------------------------------------------------------------
# Fixed match — host pre-assigns players to teams, map is random on start
# ---------------------------------------------------------------------------

class FixedMatchLobby:
    def __init__(self, size: int, host_id: int, pool: str):
        self.size = size
        self.host_id = host_id
        self.pool = pool
        self.team_a: list[int] = []
        self.team_b: list[int] = []
        self.player_names: dict[int, str] = {}
        self.map_choice: dict | None = None

    def embed(self, guild: discord.Guild | None = None):
        embed = discord.Embed(
            title=f"📋 Fixed Match — {self.size}v{self.size} ({self.pool} pool)",
            color=discord.Color.teal(),
        )
        a_names = "\n".join(f"<@{uid}>" for uid in self.team_a) or "_empty_"
        b_names = "\n".join(f"<@{uid}>" for uid in self.team_b) or "_empty_"
        embed.add_field(name=f"Team A ({len(self.team_a)}/{self.size})", value=a_names, inline=True)
        embed.add_field(name=f"Team B ({len(self.team_b)}/{self.size})", value=b_names, inline=True)
        embed.set_footer(text="Host: add players with the buttons or /match fixed add. Force Start when ready.")
        return embed


class FixedMatchView(discord.ui.View):
    def __init__(self, lobby: FixedMatchLobby):
        super().__init__(timeout=600)
        self.lobby = lobby

    async def refresh(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.lobby.embed(interaction.guild), view=self)

    def all_in(self, uid):
        return uid in self.lobby.team_a or uid in self.lobby.team_b

    @discord.ui.button(label="Join Team A", style=discord.ButtonStyle.blurple)
    async def join_a(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if self.all_in(uid):
            await interaction.response.send_message("Already in lobby.", ephemeral=True); return
        if len(self.lobby.team_a) >= self.lobby.size:
            await interaction.response.send_message("Team A is full.", ephemeral=True); return
        self.lobby.team_a.append(uid)
        self.lobby.player_names[uid] = interaction.user.display_name
        await self.refresh(interaction)

    @discord.ui.button(label="Join Team B", style=discord.ButtonStyle.red)
    async def join_b(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if self.all_in(uid):
            await interaction.response.send_message("Already in lobby.", ephemeral=True); return
        if len(self.lobby.team_b) >= self.lobby.size:
            await interaction.response.send_message("Team B is full.", ephemeral=True); return
        self.lobby.team_b.append(uid)
        self.lobby.player_names[uid] = interaction.user.display_name
        await self.refresh(interaction)

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.gray)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid in self.lobby.team_a:
            self.lobby.team_a.remove(uid)
        elif uid in self.lobby.team_b:
            self.lobby.team_b.remove(uid)
        else:
            await interaction.response.send_message("Not in lobby.", ephemeral=True); return
        await self.refresh(interaction)

    @discord.ui.button(label="🎲 Force Start", style=discord.ButtonStyle.green)
    async def force_start(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.lobby.host_id:
            await interaction.response.send_message("Only the host can force start.", ephemeral=True); return
        if not self.lobby.team_a or not self.lobby.team_b:
            await interaction.response.send_message("Both teams need at least one player.", ephemeral=True); return
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(embed=self.lobby.embed(interaction.guild), view=self)
        await launch_fixed_match(interaction.channel, self.lobby, interaction.guild)


async def launch_fixed_match(channel, lobby: FixedMatchLobby, guild: discord.Guild):
    chosen = pick_random_map(lobby.pool)
    lobby.map_choice = chosen

    a_mentions = " ".join(f"<@{uid}>" for uid in lobby.team_a)
    b_mentions = " ".join(f"<@{uid}>" for uid in lobby.team_b)

    embed = discord.Embed(
        title=f"🗺️ Map Selected: {chosen['name']}",
        description=f"**Team A:** {a_mentions}\n**Team B:** {b_mentions}\n\nReport the result below when done.",
        color=discord.Color.dark_gold(),
    )
    if chosen.get("image"):
        embed.set_image(url=chosen["image"])

    team_a_data = [(uid, lobby.player_names.get(uid, str(uid))) for uid in lobby.team_a]
    team_b_data = [(uid, lobby.player_names.get(uid, str(uid))) for uid in lobby.team_b]
    result_view = TeamResultView(lobby, team_a_data, team_b_data)
    await channel.send(embed=embed, view=result_view)


# ---------------------------------------------------------------------------
# Random match — bot randomly splits the player pool into two teams
# ---------------------------------------------------------------------------

class RandomMatchLobby:
    def __init__(self, size: int, host_id: int, pool: str):
        self.size = size
        self.host_id = host_id
        self.pool = pool
        self.players: list[int] = []
        self.player_names: dict[int, str] = {}
        self.map_choice: dict | None = None

    def total_needed(self):
        return self.size * 2

    def embed(self):
        embed = discord.Embed(
            title=f"🎲 Random Match — {self.size}v{self.size} ({self.pool} pool)",
            color=discord.Color.orange(),
        )
        names = "\n".join(f"<@{uid}>" for uid in self.players) or "_no players yet_"
        embed.add_field(
            name=f"Players ({len(self.players)}/{self.total_needed()})",
            value=names,
            inline=False,
        )
        embed.set_footer(text="Join below. Host force-starts when enough players are in — teams get randomized.")
        return embed


class RandomMatchView(discord.ui.View):
    def __init__(self, lobby: RandomMatchLobby):
        super().__init__(timeout=600)
        self.lobby = lobby

    async def refresh(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.lobby.embed(), view=self)

    @discord.ui.button(label="Join Queue", style=discord.ButtonStyle.blurple)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid in self.lobby.players:
            await interaction.response.send_message("Already in queue.", ephemeral=True); return
        if len(self.lobby.players) >= self.lobby.total_needed():
            await interaction.response.send_message("Queue is full.", ephemeral=True); return
        self.lobby.players.append(uid)
        self.lobby.player_names[uid] = interaction.user.display_name
        await self.refresh(interaction)

    @discord.ui.button(label="Leave Queue", style=discord.ButtonStyle.gray)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid not in self.lobby.players:
            await interaction.response.send_message("Not in queue.", ephemeral=True); return
        self.lobby.players.remove(uid)
        await self.refresh(interaction)

    @discord.ui.button(label="🎲 Randomize & Start", style=discord.ButtonStyle.green)
    async def randomize(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.lobby.host_id:
            await interaction.response.send_message("Only the host can start.", ephemeral=True); return
        if len(self.lobby.players) < 2:
            await interaction.response.send_message("Need at least 2 players.", ephemeral=True); return
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(embed=self.lobby.embed(), view=self)
        await launch_random_match(interaction.channel, self.lobby)


async def launch_random_match(channel, lobby: RandomMatchLobby):
    pool = lobby.players[:]
    random.shuffle(pool)
    half = len(pool) // 2
    team_a_ids = pool[:half]
    team_b_ids = pool[half:]

    chosen = pick_random_map(lobby.pool)
    lobby.map_choice = chosen

    team_a_data = [(uid, lobby.player_names.get(uid, str(uid))) for uid in team_a_ids]
    team_b_data = [(uid, lobby.player_names.get(uid, str(uid))) for uid in team_b_ids]

    a_mentions = " ".join(f"<@{uid}>" for uid in team_a_ids)
    b_mentions = " ".join(f"<@{uid}>" for uid in team_b_ids)

    embed = discord.Embed(
        title=f"🗺️ Map: {chosen['name']} — Teams Randomized",
        description=f"**Team A:** {a_mentions}\n**Team B:** {b_mentions}\n\nReport the result below when done.",
        color=discord.Color.dark_gold(),
    )
    if chosen.get("image"):
        embed.set_image(url=chosen["image"])

    # Build a fake lobby object for the result view
    class _FakeLobby:
        pass
    fake = _FakeLobby()
    fake.map_choice = chosen
    fake.team_a = team_a_ids
    fake.team_b = team_b_ids
    fake.player_names = lobby.player_names

    result_view = TeamResultView(fake, team_a_data, team_b_data)
    await channel.send(embed=embed, view=result_view)


# ---------------------------------------------------------------------------
# Shared result view for both fixed and random matches
# ---------------------------------------------------------------------------

class TeamResultView(discord.ui.View):
    def __init__(self, lobby, team_a_data, team_b_data):
        super().__init__(timeout=3600)
        self.lobby = lobby
        self.team_a_data = team_a_data
        self.team_b_data = team_b_data
        self.reported = False

    def is_participant(self, uid):
        a_ids = [x[0] for x in self.team_a_data]
        b_ids = [x[0] for x in self.team_b_data]
        return uid in a_ids or uid in b_ids

    async def finalize(self, interaction: discord.Interaction, team_a_won: bool):
        if self.reported:
            await interaction.response.send_message("Already reported.", ephemeral=True); return
        if not self.is_participant(interaction.user.id):
            await interaction.response.send_message("Only match participants can report.", ephemeral=True); return

        self.reported = True
        for item in self.children:
            item.disabled = True

        changes = update_team_elo(self.team_a_data, self.team_b_data, team_a_won)
        winner_label = "Team A" if team_a_won else "Team B"
        map_name = self.lobby.map_choice["name"] if self.lobby.map_choice else "Unknown"

        lines = [f"**Winner: {winner_label}** on {map_name}", ""]
        for name, before, after in changes:
            diff = after - before
            sign = "+" if diff >= 0 else ""
            lines.append(f"{name}: {before} → **{after}** ({sign}{diff})")

        embed = discord.Embed(
            title="📊 Match Result",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Team A Won", style=discord.ButtonStyle.blurple)
    async def team_a_won(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.finalize(interaction, True)

    @discord.ui.button(label="Team B Won", style=discord.ButtonStyle.red)
    async def team_b_won(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.finalize(interaction, False)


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


# /mapvote — open vote from pool
@bot.tree.command(name="mapvote", description="Start a 2-minute map vote from a random pool selection.")
@app_commands.describe(count="How many maps to vote on (default 4)", pool="Map pool to draw from")
@app_commands.autocomplete(pool=pool_autocomplete)
async def mapvote(interaction: discord.Interaction, count: int = 4, pool: str = DEFAULT_POOL):
    try:
        map_list = get_pool(pool)
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True); return
    count = max(2, min(count, len(map_list)))
    candidates = random.sample(map_list, count)
    view = MapVoteView(candidates)
    embed = view.build_embed(view.tally_text())
    embed.title = f"🗺️ Map Vote — {pool} pool"
    await interaction.response.send_message(embed=embed, view=view)
    view.message = await interaction.original_response()


# /randommap — instant random pick
@bot.tree.command(name="randommap", description="Instantly pick one random map from a pool.")
@app_commands.describe(pool="Map pool to draw from")
@app_commands.autocomplete(pool=pool_autocomplete)
async def randommap(interaction: discord.Interaction, pool: str = DEFAULT_POOL):
    try:
        m = pick_random_map(pool)
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True); return
    embed = discord.Embed(title=f"🎲 Random map ({pool}): {m['name']}", color=discord.Color.orange())
    if m.get("image"):
        embed.set_image(url=m["image"])
    await interaction.response.send_message(embed=embed)


# match command group
match_group = app_commands.Group(name="match", description="Create fixed or random team matches")


@match_group.command(name="fixed", description="Create a match where you assign players to teams manually.")
@app_commands.describe(size="Players per team (1–6)", pool="Map pool for this match")
@app_commands.choices(size=SIZE_CHOICES)
@app_commands.autocomplete(pool=pool_autocomplete)
async def match_fixed(interaction: discord.Interaction, size: app_commands.Choice[int], pool: str = DEFAULT_POOL):
    if pool not in MAP_POOLS:
        await interaction.response.send_message(f"No pool named '{pool}'.", ephemeral=True); return
    lobby = FixedMatchLobby(size.value, interaction.user.id, pool)
    # Host auto-joins Team A
    lobby.team_a.append(interaction.user.id)
    lobby.player_names[interaction.user.id] = interaction.user.display_name
    view = FixedMatchView(lobby)
    await interaction.response.send_message(embed=lobby.embed(interaction.guild), view=view)


@match_group.command(name="random", description="Create a match where teams are randomized from a queue.")
@app_commands.describe(size="Players per team (1–6)", pool="Map pool for this match")
@app_commands.choices(size=SIZE_CHOICES)
@app_commands.autocomplete(pool=pool_autocomplete)
async def match_random(interaction: discord.Interaction, size: app_commands.Choice[int], pool: str = DEFAULT_POOL):
    if pool not in MAP_POOLS:
        await interaction.response.send_message(f"No pool named '{pool}'.", ephemeral=True); return
    lobby = RandomMatchLobby(size.value, interaction.user.id, pool)
    lobby.players.append(interaction.user.id)
    lobby.player_names[interaction.user.id] = interaction.user.display_name
    view = RandomMatchView(lobby)
    await interaction.response.send_message(embed=lobby.embed(), view=view)


bot.tree.add_command(match_group)


# /report — 1v1 result
@bot.tree.command(name="report", description="Report a 1v1 result to update ELO.")
@app_commands.describe(winner="Player who won", loser="Player who lost")
async def report(interaction: discord.Interaction, winner: discord.Member, loser: discord.Member):
    if winner.id == loser.id:
        await interaction.response.send_message("Winner and loser can't be the same person.", ephemeral=True); return
    (w_before, w_after), (l_before, l_after) = update_elo_1v1(
        winner.id, winner.display_name, loser.id, loser.display_name
    )
    embed = discord.Embed(title="📊 Match Reported", color=discord.Color.gold())
    embed.add_field(
        name=f"🏆 {winner.display_name}",
        value=f"{w_before} → **{w_after}** (+{w_after - w_before})",
        inline=True,
    )
    embed.add_field(
        name=f"💀 {loser.display_name}",
        value=f"{l_before} → **{l_after}** ({l_after - l_before})",
        inline=True,
    )
    await interaction.response.send_message(embed=embed)


# /elo — check ELO
@bot.tree.command(name="elo", description="Check your ELO or someone else's.")
async def elo(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    p = get_or_create_player(member.id, member.display_name)
    embed = discord.Embed(title=f"{member.display_name}'s ELO", color=discord.Color.blue())
    embed.add_field(name="ELO", value=str(p["elo"]))
    embed.add_field(name="Wins", value=str(p["wins"]))
    embed.add_field(name="Losses", value=str(p["losses"]))
    wr = round(p["wins"] / (p["wins"] + p["losses"]) * 100) if (p["wins"] + p["losses"]) > 0 else 0
    embed.add_field(name="Win rate", value=f"{wr}%")
    await interaction.response.send_message(embed=embed)


# /leaderboard
@bot.tree.command(name="leaderboard", description="Show the top 10 ELO leaderboard.")
async def leaderboard(interaction: discord.Interaction):
    rows = get_leaderboard(10)
    if not rows:
        await interaction.response.send_message("No players yet — report a match with /report or finish a team match."); return
    lines = []
    for i, (username, elo_val, wins, losses) in enumerate(rows, start=1):
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
        lines.append(f"{medal} **{username}** — {elo_val} ELO ({wins}W / {losses}L)")
    embed = discord.Embed(title="🏆 ELO Leaderboard", description="\n".join(lines), color=discord.Color.purple())
    await interaction.response.send_message(embed=embed)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN is not set.")
    bot.run(TOKEN)
