import os
import json
import random
import sqlite3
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
# Maps
# ---------------------------------------------------------------------------

def load_maps():
    with open(MAPS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)["maps"]

MAPS = load_maps()

def pick_random_map() -> dict:
    return random.choice(MAPS)

def pick_random_candidates(count: int = 3) -> list:
    count = max(2, min(count, len(MAPS)))
    return random.sample(MAPS, count)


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
        conn.execute("INSERT INTO players (user_id, username, elo, wins, losses) VALUES (?, ?, ?, 0, 0)", (user_id, username, STARTING_ELO))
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

def get_leaderboard(limit: int = 10):
    conn = sqlite3.connect(DB_FILE)
    cur = conn.execute("SELECT username, elo, wins, losses FROM players ORDER BY elo DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    return rows


# ---------------------------------------------------------------------------
# Match summary embed builder
# ---------------------------------------------------------------------------

def build_match_embed(size, team_a_data, team_b_data, chosen_map, rerolls=None):
    """
    team_a_data / team_b_data: list of (user_id, username, elo)
    chosen_map: dict with name and image keys
    rerolls: list of strings like "PlayerName skipped MapName"
    """
    avg_a = sum(e for _, _, e in team_a_data) / len(team_a_data)
    avg_b = sum(e for _, _, e in team_b_data) / len(team_b_data)
    delta = abs(round(avg_a - avg_b))

    # Win prediction via ELO expected score
    pred_a = round(100 / (1 + 10 ** ((avg_b - avg_a) / 400)))
    pred_b = 100 - pred_a

    # Team rosters
    a_lines = "\n".join(f"<@{uid}> {elo}" for uid, _, elo in team_a_data)
    b_lines = "\n".join(f"<@{uid}> {elo}" for uid, _, elo in team_b_data)

    embed = discord.Embed(
        title=f"🎮 {size}v{size} Match",
        color=discord.Color.blurple(),
    )

    embed.add_field(name="🟦 Team A", value=a_lines, inline=True)
    embed.add_field(name="🟥 Team B", value=b_lines, inline=True)

    if rerolls:
        embed.add_field(name="Rerolls", value="\n".join(rerolls), inline=True)
    else:
        embed.add_field(name="\u200b", value="\u200b", inline=True)

    embed.add_field(
        name="Balance",
        value=f"A **{round(avg_a)}** vs B **{round(avg_b)}** (Δ {delta})",
        inline=False,
    )
    embed.add_field(
        name="🎯 Prediction",
        value=f"🟦 Team A **{pred_a}%** · 🟥 Team B **{pred_b}%**",
        inline=False,
    )
    embed.add_field(
        name="🗺️ Map",
        value=chosen_map["name"],
        inline=False,
    )
    if chosen_map.get("image"):
        embed.set_image(url=chosen_map["image"])

    return embed


# ---------------------------------------------------------------------------
# Map vote view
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
# Fixed match
# ---------------------------------------------------------------------------

class FixedMatchLobby:
    def __init__(self, size: int, host_id: int):
        self.size = size
        self.host_id = host_id
        self.team_a = []
        self.team_b = []
        self.player_names = {}
        self.map_choice = None
        self.rerolls = []
        self.current_map = None

    def embed(self):
        embed = discord.Embed(title=f"📋 Fixed Match — {self.size}v{self.size}", color=discord.Color.teal())
        a_names = "\n".join(f"<@{uid}>" for uid in self.team_a) or "_empty_"
        b_names = "\n".join(f"<@{uid}>" for uid in self.team_b) or "_empty_"
        embed.add_field(name=f"🟦 Team A ({len(self.team_a)}/{self.size})", value=a_names, inline=True)
        embed.add_field(name=f"🟥 Team B ({len(self.team_b)}/{self.size})", value=b_names, inline=True)
        embed.set_footer(text="Join a team below. Host hits Force Start when ready.")
        return embed


class FixedMatchView(discord.ui.View):
    def __init__(self, lobby: FixedMatchLobby):
        super().__init__(timeout=600)
        self.lobby = lobby

    async def refresh(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.lobby.embed(), view=self)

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
        await interaction.response.edit_message(embed=self.lobby.embed(), view=self)
        await launch_fixed_match(interaction.channel, self.lobby)


async def launch_fixed_match(channel, lobby: FixedMatchLobby):
    chosen = pick_random_map()
    lobby.map_choice = chosen
    lobby.current_map = chosen

    team_a_data = [(uid, lobby.player_names.get(uid, str(uid)), get_or_create_player(uid, lobby.player_names.get(uid, str(uid)))["elo"]) for uid in lobby.team_a]
    team_b_data = [(uid, lobby.player_names.get(uid, str(uid)), get_or_create_player(uid, lobby.player_names.get(uid, str(uid)))["elo"]) for uid in lobby.team_b]

    embed = build_match_embed(lobby.size, team_a_data, team_b_data, chosen, lobby.rerolls or None)

    team_a_tuples = [(uid, name) for uid, name, _ in team_a_data]
    team_b_tuples = [(uid, name) for uid, name, _ in team_b_data]
    result_view = MatchResultView(lobby, team_a_tuples, team_b_tuples, team_a_data, team_b_data)
    await channel.send(embed=embed, view=result_view)


# ---------------------------------------------------------------------------
# Random match
# ---------------------------------------------------------------------------

class RandomMatchLobby:
    def __init__(self, size: int, host_id: int):
        self.size = size
        self.host_id = host_id
        self.players = []
        self.player_names = {}
        self.map_choice = None
        self.rerolls = []
        self.current_map = None

    def total_needed(self):
        return self.size * 2

    def embed(self):
        embed = discord.Embed(title=f"🎲 Random Match — {self.size}v{self.size}", color=discord.Color.orange())
        names = "\n".join(f"<@{uid}>" for uid in self.players) or "_no players yet_"
        embed.add_field(name=f"Players ({len(self.players)}/{self.total_needed()})", value=names, inline=False)
        embed.set_footer(text="Join below. Host randomizes teams and picks map when ready.")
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
    chosen = pick_random_map()
    lobby.map_choice = chosen
    lobby.current_map = chosen

    team_a_data = [(uid, lobby.player_names.get(uid, str(uid)), get_or_create_player(uid, lobby.player_names.get(uid, str(uid)))["elo"]) for uid in team_a_ids]
    team_b_data = [(uid, lobby.player_names.get(uid, str(uid)), get_or_create_player(uid, lobby.player_names.get(uid, str(uid)))["elo"]) for uid in team_b_ids]

    embed = build_match_embed(lobby.size, team_a_data, team_b_data, chosen, lobby.rerolls or None)

    class _Lobby:
        map_choice = chosen
        current_map = chosen
        team_a = team_a_ids
        team_b = team_b_ids
        player_names = lobby.player_names
        rerolls = lobby.rerolls

    team_a_tuples = [(uid, name) for uid, name, _ in team_a_data]
    team_b_tuples = [(uid, name) for uid, name, _ in team_b_data]
    result_view = MatchResultView(_Lobby(), team_a_tuples, team_b_tuples, team_a_data, team_b_data)
    await channel.send(embed=embed, view=result_view)


# ---------------------------------------------------------------------------
# Match result view — with Reroll button
# ---------------------------------------------------------------------------

class MatchResultView(discord.ui.View):
    def __init__(self, lobby, team_a_tuples, team_b_tuples, team_a_data, team_b_data):
        super().__init__(timeout=3600)
        self.lobby = lobby
        self.team_a_tuples = team_a_tuples   # (uid, name)
        self.team_b_tuples = team_b_tuples
        self.team_a_data = team_a_data       # (uid, name, elo)
        self.team_b_data = team_b_data
        self.reported = False
        self.reroll_used = set()

    def is_participant(self, uid):
        return uid in [x[0] for x in self.team_a_tuples] or uid in [x[0] for x in self.team_b_tuples]

    @discord.ui.button(label="🔄 Reroll Map", style=discord.ButtonStyle.gray)
    async def reroll(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if not self.is_participant(uid):
            await interaction.response.send_message("Only match participants can reroll.", ephemeral=True); return
        if uid in self.reroll_used:
            await interaction.response.send_message("You already used your reroll.", ephemeral=True); return
        self.reroll_used.add(uid)
        old_map = self.lobby.current_map["name"]
        new_map = pick_random_map()
        self.lobby.current_map = new_map
        self.lobby.map_choice = new_map
        name = interaction.user.display_name
        if not hasattr(self.lobby, 'rerolls') or self.lobby.rerolls is None:
            self.lobby.rerolls = []
        self.lobby.rerolls.append(f"@{name} skipped **{old_map}**")
        size = len(self.team_a_tuples)
        embed = build_match_embed(size, self.team_a_data, self.team_b_data, new_map, self.lobby.rerolls)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🟦 Team A Won", style=discord.ButtonStyle.blurple)
    async def team_a_won(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.finalize(interaction, True)

    @discord.ui.button(label="🟥 Team B Won", style=discord.ButtonStyle.red)
    async def team_b_won(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.finalize(interaction, False)

    async def finalize(self, interaction: discord.Interaction, team_a_won: bool):
        if self.reported:
            await interaction.response.send_message("Already reported.", ephemeral=True); return
        if not self.is_participant(interaction.user.id):
            await interaction.response.send_message("Only match participants can report.", ephemeral=True); return
        self.reported = True
        for item in self.children:
            item.disabled = True
        changes = update_team_elo(self.team_a_tuples, self.team_b_tuples, team_a_won)
        winner_label = "🟦 Team A" if team_a_won else "🟥 Team B"
        map_name = self.lobby.map_choice["name"] if self.lobby.map_choice else "Unknown"
        lines = [f"**Winner: {winner_label}** on {map_name}", ""]
        for name, before, after in changes:
            diff = after - before
            lines.append(f"{name}: {before} → **{after}** ({'+' if diff >= 0 else ''}{diff})")
        embed = discord.Embed(title="📊 Match Result", description="\n".join(lines), color=discord.Color.gold())
        await interaction.response.edit_message(embed=embed, view=self)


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


@bot.tree.command(name="mapvote", description="Start a 2-minute vote — maps picked randomly.")
@app_commands.describe(count="How many maps to vote on (default 3)")
async def mapvote(interaction: discord.Interaction, count: int = 3):
    candidates = pick_random_candidates(count)
    view = MapVoteView(candidates)
    embed = view.build_embed(view.tally_text())
    embed.title = "🗺️ Map Vote — Pick your map!"
    await interaction.response.send_message(embed=embed, view=view)
    view.message = await interaction.original_response()


@bot.tree.command(name="randommap", description="Instantly pick one random map.")
async def randommap(interaction: discord.Interaction):
    m = pick_random_map()
    embed = discord.Embed(title=f"🎲 Random Map: {m['name']}", color=discord.Color.orange())
    if m.get("image"):
        embed.set_image(url=m["image"])
    await interaction.response.send_message(embed=embed)


match_group = app_commands.Group(name="match", description="Create fixed or random team matches")


@match_group.command(name="fixed", description="Assign players to teams manually — map picked randomly on start.")
@app_commands.describe(size="Players per team (1–6)")
@app_commands.choices(size=SIZE_CHOICES)
async def match_fixed(interaction: discord.Interaction, size: app_commands.Choice[int]):
    lobby = FixedMatchLobby(size.value, interaction.user.id)
    lobby.team_a.append(interaction.user.id)
    lobby.player_names[interaction.user.id] = interaction.user.display_name
    view = FixedMatchView(lobby)
    await interaction.response.send_message(embed=lobby.embed(), view=view)


@match_group.command(name="random", description="Everyone joins a queue — teams and map randomized on start.")
@app_commands.describe(size="Players per team (1–6)")
@app_commands.choices(size=SIZE_CHOICES)
async def match_random(interaction: discord.Interaction, size: app_commands.Choice[int]):
    lobby = RandomMatchLobby(size.value, interaction.user.id)
    lobby.players.append(interaction.user.id)
    lobby.player_names[interaction.user.id] = interaction.user.display_name
    view = RandomMatchView(lobby)
    await interaction.response.send_message(embed=lobby.embed(), view=view)


bot.tree.add_command(match_group)


@bot.tree.command(name="report", description="Report a 1v1 result to update ELO.")
@app_commands.describe(winner="Player who won", loser="Player who lost")
async def report(interaction: discord.Interaction, winner: discord.Member, loser: discord.Member):
    if winner.id == loser.id:
        await interaction.response.send_message("Can't be the same person.", ephemeral=True); return
    (w_before, w_after), (l_before, l_after) = update_elo_1v1(winner.id, winner.display_name, loser.id, loser.display_name)
    embed = discord.Embed(title="📊 Match Reported", color=discord.Color.gold())
    embed.add_field(name=f"🏆 {winner.display_name}", value=f"{w_before} → **{w_after}** (+{w_after - w_before})", inline=True)
    embed.add_field(name=f"💀 {loser.display_name}", value=f"{l_before} → **{l_after}** ({l_after - l_before})", inline=True)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="elo", description="Check your ELO or someone else's.")
async def elo(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    p = get_or_create_player(member.id, member.display_name)
    wr = round(p["wins"] / (p["wins"] + p["losses"]) * 100) if (p["wins"] + p["losses"]) > 0 else 0
    embed = discord.Embed(title=f"{member.display_name}'s ELO", color=discord.Color.blue())
    embed.add_field(name="ELO", value=str(p["elo"]))
    embed.add_field(name="Wins", value=str(p["wins"]))
    embed.add_field(name="Losses", value=str(p["losses"]))
    embed.add_field(name="Win rate", value=f"{wr}%")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="leaderboard", description="Show the top 10 ELO leaderboard.")
async def leaderboard(interaction: discord.Interaction):
    rows = get_leaderboard(10)
    if not rows:
        await interaction.response.send_message("No players yet — finish a match first."); return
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
