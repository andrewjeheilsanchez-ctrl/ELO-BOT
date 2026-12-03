import os
import io
import json
import random
from itertools import combinations
import re
import sqlite3
import uuid
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")
VOTE_DURATION_SECONDS = 120
ELOMATCH_DURATION_SECONDS = 120
STARTING_ELO = 1000
K_FACTOR = 32
STARTING_BALANCE = 50_000
BET_WINDOW_SECONDS = 180
WIN_BONUS = 1_000           # paid to every player on the winning team
DAILY_AMOUNT = 1_000        # /daily
DAILY_COOLDOWN_SECONDS = 24 * 60 * 60
MIN_ODDS = 1.05
MAX_ODDS = 10.0
WIN_SCORE = 3  # matches are first to 3
MAPS_FILE = os.path.join(os.path.dirname(__file__), "maps.json")
# All ratings, matches and money live in this one file. Set DB_PATH in .env to keep it
# somewhere that updates don't overwrite. A relative path is relative to this script.
DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.getenv("DB_PATH") or "elo.db")
BACKUPS_TO_KEEP = 10

TEAM_A_VC_NAME = "TEAM A"
TEAM_B_VC_NAME = "TEAM B"
LOBBY_VC_NAME = "General"

intents = discord.Intents.default()
intents.members = True
intents.voice_states = True
bot = commands.Bot(command_prefix="!", intents=intents)


# ---------------------------------------------------------------------------
# Maps
# ---------------------------------------------------------------------------

def load_maps():
    with open(MAPS_FILE, "r", encoding="utf-8") as f:
        # A map listed twice would get double the chance, so keep one entry per name.
        return list({m["name"]: m for m in json.load(f)["maps"]}.values())

MAPS = load_maps()

# Map rotation: every map is picked once before any map can be picked again.
# Used maps are stored in the database so a restart doesn't reset the rotation.

def unused_maps() -> list:
    conn = sqlite3.connect(DB_FILE)
    used = {row[0] for row in conn.execute("SELECT name FROM used_maps")}
    conn.close()
    return [m for m in MAPS if m["name"] not in used]

def mark_map_used(name: str):
    new_cycle = not unused_maps()
    conn = sqlite3.connect(DB_FILE)
    with conn:
        if new_cycle:
            conn.execute("DELETE FROM used_maps")
        conn.execute("INSERT OR IGNORE INTO used_maps (name) VALUES (?)", (name,))
    conn.close()

def pick_random_map(exclude: str = None) -> dict:
    """Picks from the maps not yet played this cycle. `exclude` stops a reroll giving the same map."""
    pool = [m for m in unused_maps() if m["name"] != exclude]
    if not pool:
        conn = sqlite3.connect(DB_FILE)
        with conn:
            conn.execute("DELETE FROM used_maps")
        conn.close()
        pool = [m for m in MAPS if m["name"] != exclude] or MAPS
    chosen = random.choice(pool)
    mark_map_used(chosen["name"])
    return chosen

def pick_random_candidates(count: int = 3) -> list:
    """Distinct maps for a vote, taken from the unplayed ones. Only the vote winner counts as played."""
    count = max(2, min(count, len(MAPS)))
    fresh = unused_maps() or MAPS
    chosen = random.sample(fresh, min(count, len(fresh)))
    if len(chosen) < 2:  # a vote needs two options
        others = [m for m in MAPS if m not in chosen]
        chosen += random.sample(others, min(1, len(others)))
    return chosen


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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS matches (
            match_id INTEGER PRIMARY KEY AUTOINCREMENT,
            reported_at TEXT NOT NULL,
            reported_by INTEGER,
            map_name TEXT,
            winner TEXT,
            undone INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS match_players (
            match_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            elo_before INTEGER NOT NULL,
            elo_after INTEGER NOT NULL,
            result TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS season_history (
            season_id INTEGER PRIMARY KEY AUTOINCREMENT,
            ended_at TEXT NOT NULL,
            label TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS season_results (
            season_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            final_elo INTEGER NOT NULL,
            wins INTEGER NOT NULL,
            losses INTEGER NOT NULL,
            rank INTEGER NOT NULL
        )
    """)
    conn.execute("CREATE TABLE IF NOT EXISTS used_maps (name TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE IF NOT EXISTS match_rewards (match_id INTEGER NOT NULL, user_id INTEGER NOT NULL, amount INTEGER NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS daily_claims (user_id INTEGER PRIMARY KEY, claimed_at INTEGER NOT NULL)")
    # Per match size ratings. The `players` table stays as the overall rating.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ratings (
            user_id INTEGER NOT NULL,
            size INTEGER NOT NULL,
            elo INTEGER NOT NULL,
            wins INTEGER NOT NULL DEFAULT 0,
            losses INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, size)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rating_changes (
            match_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            size INTEGER NOT NULL,
            elo_before INTEGER NOT NULL,
            elo_after INTEGER NOT NULL,
            result TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS season_size_results (
            season_id INTEGER NOT NULL,
            size INTEGER NOT NULL,
            username TEXT NOT NULL,
            final_elo INTEGER NOT NULL,
            wins INTEGER NOT NULL,
            losses INTEGER NOT NULL,
            rank INTEGER NOT NULL
        )
    """)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(matches)")]
    for column in ("score_a", "score_b"):
        if column not in columns:
            conn.execute(f"ALTER TABLE matches ADD COLUMN {column} INTEGER")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lineups (
            lineup_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER,
            size INTEGER NOT NULL,
            team_a TEXT NOT NULL,
            team_b TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS wallets (
            user_id INTEGER PRIMARY KEY,
            balance INTEGER NOT NULL
        )
    """)
    # status: open -> won / lost / refunded; won / lost -> voided if the match is rewound
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bets (
            bet_id INTEGER PRIMARY KEY AUTOINCREMENT,
            lineup_message_id TEXT NOT NULL,
            match_id INTEGER,
            user_id INTEGER NOT NULL,
            team TEXT NOT NULL,
            amount INTEGER NOT NULL,
            odds REAL NOT NULL,
            payout INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'open'
        )
    """)
    # One time only: existing players start each size at their current ELO.
    if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
        for size in range(1, 7):
            conn.execute("INSERT OR IGNORE INTO ratings (user_id, size, elo) SELECT user_id, ?, elo FROM players", (size,))
        conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Per match size ratings
# ---------------------------------------------------------------------------

def get_size_rating(user_id: int, username: str, size: int) -> dict:
    get_or_create_player(user_id, username)  # keeps the overall record and username current
    conn = sqlite3.connect(DB_FILE)
    with conn:
        conn.execute("INSERT OR IGNORE INTO ratings (user_id, size, elo) VALUES (?, ?, ?)", (user_id, size, STARTING_ELO))
        elo_val, wins, losses = conn.execute(
            "SELECT elo, wins, losses FROM ratings WHERE user_id = ? AND size = ?", (user_id, size)
        ).fetchone()
    conn.close()
    return {"user_id": user_id, "username": username, "elo": elo_val, "wins": wins, "losses": losses}


def update_size_elo(team_a, team_b, team_a_won: bool, size: int) -> list:
    """Same ELO formula as the overall rating, applied to one match size."""
    players_a = [get_size_rating(uid, name, size) for uid, name in team_a]
    players_b = [get_size_rating(uid, name, size) for uid, name in team_b]
    avg = lambda team: sum(p["elo"] for p in team) / len(team)
    expected_a = 1 / (1 + 10 ** ((avg(players_b) - avg(players_a)) / 400))
    changes = []
    conn = sqlite3.connect(DB_FILE)
    with conn:
        for team, won, expected in ((players_a, team_a_won, expected_a), (players_b, not team_a_won, 1 - expected_a)):
            for p in team:
                new_elo = max(100, round(p["elo"] + K_FACTOR * (int(won) - expected)))
                conn.execute(
                    "UPDATE ratings SET elo = ?, wins = wins + ?, losses = losses + ? WHERE user_id = ? AND size = ?",
                    (new_elo, int(won), int(not won), p["user_id"], size),
                )
                changes.append({"user_id": p["user_id"], "username": p["username"], "size": size,
                                "elo_before": p["elo"], "elo_after": new_elo, "result": "win" if won else "loss"})
    conn.close()
    return changes


def give_elo(user_id: int, username: str, amount: int, size: int = None) -> list:
    """
    Adds (or with a negative amount, removes) ELO. With a size, only that size changes;
    without one, overall and every size change. Returns (label, before, after) rows.
    """
    sizes = [size] if size else list(range(1, 7))
    changes = []
    if not size:
        before = get_or_create_player(user_id, username)["elo"]
        changes.append(["Overall", before, max(100, before + amount), None])
    for n in sizes:
        before = get_size_rating(user_id, username, n)["elo"]
        changes.append([f"{n}v{n}", before, max(100, before + amount), n])
    conn = sqlite3.connect(DB_FILE)
    with conn:
        for _, _, after, n in changes:
            if n is None:
                conn.execute("UPDATE players SET elo = ? WHERE user_id = ?", (after, user_id))
            else:
                conn.execute("UPDATE ratings SET elo = ? WHERE user_id = ? AND size = ?", (after, user_id, n))
    conn.close()
    return [(label, before, after) for label, before, after, _ in changes]


def get_size_leaderboard(size: int, limit: int = 10):
    """Only players who have played this size. limit=-1 returns everyone."""
    conn = sqlite3.connect(DB_FILE)
    rows = conn.execute(
        "SELECT p.username, r.elo, r.wins, r.losses FROM ratings r JOIN players p USING (user_id) "
        "WHERE r.size = ? AND r.wins + r.losses > 0 ORDER BY r.elo DESC LIMIT ?",
        (size, limit),
    ).fetchall()
    conn.close()
    return rows


# ---------------------------------------------------------------------------
# Saved lineups (for copying a match)
# ---------------------------------------------------------------------------

def save_lineup(guild_id, size: int, team_a: list, team_b: list) -> int:
    """team_a / team_b: list of (user_id, username)."""
    conn = sqlite3.connect(DB_FILE)
    with conn:
        lineup_id = conn.execute(
            "INSERT INTO lineups (guild_id, size, team_a, team_b) VALUES (?, ?, ?, ?)",
            (guild_id, size, json.dumps(team_a), json.dumps(team_b)),
        ).lastrowid
    conn.close()
    return lineup_id


def get_lineup(lineup_id: int, guild_id):
    """Returns (size, team_a, team_b) or None. Lineups are only visible in their own server."""
    conn = sqlite3.connect(DB_FILE)
    row = conn.execute(
        "SELECT size, team_a, team_b FROM lineups WHERE lineup_id = ? AND guild_id IS ?", (lineup_id, guild_id)
    ).fetchone()
    conn.close()
    if row is None:
        return None
    return row[0], [tuple(p) for p in json.loads(row[1])], [tuple(p) for p in json.loads(row[2])]


def latest_lineup_id(guild_id):
    conn = sqlite3.connect(DB_FILE)
    row = conn.execute("SELECT MAX(lineup_id) FROM lineups WHERE guild_id IS ?", (guild_id,)).fetchone()
    conn.close()
    return row[0]


# ---------------------------------------------------------------------------
# Betting
# ---------------------------------------------------------------------------

def calculate_odds(avg_a: float, avg_b: float) -> tuple:
    """
    Decimal odds from the ELO win probability: the favourite pays less, the underdog more.
    A winning bet returns amount * odds (this includes the original stake).
    """
    p_a = 1 / (1 + 10 ** ((avg_b - avg_a) / 400))
    clamp = lambda p: round(min(MAX_ODDS, max(MIN_ODDS, 1 / p)), 2)
    return clamp(p_a), clamp(1 - p_a)


def _ensure_wallet(conn, user_id: int):
    conn.execute("INSERT OR IGNORE INTO wallets (user_id, balance) VALUES (?, ?)", (user_id, STARTING_BALANCE))


def get_balance(user_id: int) -> int:
    conn = sqlite3.connect(DB_FILE)
    with conn:
        _ensure_wallet(conn, user_id)
        balance = conn.execute("SELECT balance FROM wallets WHERE user_id = ?", (user_id,)).fetchone()[0]
    conn.close()
    return balance


def place_bet(bet_key: str, user_id: int, team: str, amount: int, odds: float):
    """Takes the stake and records the bet in one transaction. Returns an error message, or None."""
    conn = sqlite3.connect(DB_FILE)
    try:
        with conn:
            _ensure_wallet(conn, user_id)
            if conn.execute(
                "SELECT 1 FROM bets WHERE lineup_message_id = ? AND user_id = ?", (bet_key, user_id)
            ).fetchone():
                return "You already placed a bet on this match."
            taken = conn.execute(
                "UPDATE wallets SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
                (amount, user_id, amount),
            ).rowcount
            if not taken:
                return "You don't have enough money for that bet."
            conn.execute(
                "INSERT INTO bets (lineup_message_id, user_id, team, amount, odds) VALUES (?, ?, ?, ?, ?)",
                (bet_key, user_id, team, amount, odds),
            )
        return None
    finally:
        conn.close()


def get_bets(bet_key: str) -> list:
    """Returns (user_id, team, amount, odds, payout, status) rows."""
    conn = sqlite3.connect(DB_FILE)
    rows = conn.execute(
        "SELECT user_id, team, amount, odds, payout, status FROM bets WHERE lineup_message_id = ? ORDER BY bet_id",
        (bet_key,),
    ).fetchall()
    conn.close()
    return rows


def settle_bets(bet_key: str, winning_team: str, match_id: int):
    conn = sqlite3.connect(DB_FILE)
    with conn:
        rows = conn.execute(
            "SELECT bet_id, user_id, team, amount, odds FROM bets WHERE lineup_message_id = ? AND status = 'open'",
            (bet_key,),
        ).fetchall()
        for bet_id, user_id, team, amount, odds in rows:
            won = team == winning_team
            payout = round(amount * odds) if won else 0
            conn.execute("UPDATE wallets SET balance = balance + ? WHERE user_id = ?", (payout, user_id))
            conn.execute(
                "UPDATE bets SET status = ?, payout = ?, match_id = ? WHERE bet_id = ?",
                ("won" if won else "lost", payout, match_id, bet_id),
            )
    conn.close()


def refund_open_bets(bet_key: str = None) -> int:
    """Returns stakes for one match, or for every unsettled bet if bet_key is None."""
    conn = sqlite3.connect(DB_FILE)
    with conn:
        query = "SELECT bet_id, user_id, amount FROM bets WHERE status = 'open'"
        args = ()
        if bet_key is not None:
            query += " AND lineup_message_id = ?"
            args = (bet_key,)
        rows = conn.execute(query, args).fetchall()
        for bet_id, user_id, amount in rows:
            conn.execute("UPDATE wallets SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
            conn.execute("UPDATE bets SET status = 'refunded' WHERE bet_id = ?", (bet_id,))
    conn.close()
    return len(rows)


def void_match_bets(match_id: int) -> int:
    """
    Used by /rewindmatch: puts every bettor back as if they never bet.
    A balance can go negative if winnings from a wrong result were already spent.
    """
    conn = sqlite3.connect(DB_FILE)
    with conn:
        rows = conn.execute(
            "SELECT bet_id, user_id, amount, payout FROM bets WHERE match_id = ? AND status IN ('won', 'lost')",
            (match_id,),
        ).fetchall()
        for bet_id, user_id, amount, payout in rows:
            conn.execute("UPDATE wallets SET balance = balance + ? WHERE user_id = ?", (amount - payout, user_id))
            conn.execute("UPDATE bets SET status = 'voided' WHERE bet_id = ?", (bet_id,))
    conn.close()
    return len(rows)


def pay_match_rewards(match_id: int, winner_ids: list, lost_pool: int = 0) -> dict:
    """
    Pays each winning player the win bonus plus an even share of the money lost on bets.
    Leftover credits from an uneven split go one each to the first players.
    Returns {user_id: (bonus, share)}.
    """
    share, leftover = divmod(lost_pool, len(winner_ids))
    rewards = {}
    conn = sqlite3.connect(DB_FILE)
    with conn:
        for i, user_id in enumerate(winner_ids):
            cut = share + (1 if i < leftover else 0)
            _ensure_wallet(conn, user_id)
            conn.execute("UPDATE wallets SET balance = balance + ? WHERE user_id = ?", (WIN_BONUS + cut, user_id))
            conn.execute("INSERT INTO match_rewards VALUES (?, ?, ?)", (match_id, user_id, WIN_BONUS + cut))
            rewards[user_id] = (WIN_BONUS, cut)
    conn.close()
    return rewards


def reverse_match_rewards(match_id: int):
    """Used by /rewindmatch: takes back the win bonus and pool share."""
    conn = sqlite3.connect(DB_FILE)
    with conn:
        for user_id, amount in conn.execute(
            "SELECT user_id, amount FROM match_rewards WHERE match_id = ?", (match_id,)
        ).fetchall():
            conn.execute("UPDATE wallets SET balance = balance - ? WHERE user_id = ?", (amount, user_id))
        conn.execute("DELETE FROM match_rewards WHERE match_id = ?", (match_id,))
    conn.close()


def claim_daily(user_id: int, now: int):
    """Returns (True, next_claim_time) if paid, or (False, next_claim_time) if still on cooldown."""
    conn = sqlite3.connect(DB_FILE)
    try:
        with conn:
            row = conn.execute("SELECT claimed_at FROM daily_claims WHERE user_id = ?", (user_id,)).fetchone()
            if row and now < row[0] + DAILY_COOLDOWN_SECONDS:
                return False, row[0] + DAILY_COOLDOWN_SECONDS
            _ensure_wallet(conn, user_id)
            conn.execute("UPDATE wallets SET balance = balance + ? WHERE user_id = ?", (DAILY_AMOUNT, user_id))
            conn.execute("INSERT OR REPLACE INTO daily_claims VALUES (?, ?)", (user_id, now))
        return True, now + DAILY_COOLDOWN_SECONDS
    finally:
        conn.close()


def backup_db():
    """Copies the database into a backups folder beside it, keeping the newest few."""
    if not os.path.exists(DB_FILE):
        print(f"WARNING: no database at {DB_FILE} — starting empty. If you had ratings, stop the bot and restore elo.db.")
        return
    source = sqlite3.connect(DB_FILE)
    try:
        # Don't let backups of an empty database push out good ones.
        has_table = source.execute("SELECT 1 FROM sqlite_master WHERE name = 'players'").fetchone()
        count = source.execute("SELECT COUNT(*) FROM players").fetchone()[0] if has_table else 0
        print(f"Database: {DB_FILE} ({count} players)")
        if not count:
            return
        folder = os.path.join(os.path.dirname(DB_FILE), "backups")
        os.makedirs(folder, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        target = sqlite3.connect(os.path.join(folder, f"elo-{stamp}.db"))
        source.backup(target)
        target.close()
    finally:
        source.close()
    for old in sorted(f for f in os.listdir(folder) if f.startswith("elo-"))[:-BACKUPS_TO_KEEP]:
        os.remove(os.path.join(folder, old))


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
    """Returns a list of dicts: user_id, username, elo_before, elo_after, result ('win'/'loss')."""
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
        result = "win" if team_a_won else "loss"
        if team_a_won:
            conn.execute("UPDATE players SET elo = ?, wins = wins + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        else:
            conn.execute("UPDATE players SET elo = ?, losses = losses + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        results.append({"user_id": p["user_id"], "username": p["username"], "elo_before": p["elo"], "elo_after": new_elo, "result": result})
    for p in players_b:
        new_elo = max(100, round(p["elo"] + K_FACTOR * (score_b - expected_b)))
        result = "loss" if team_a_won else "win"
        if not team_a_won:
            conn.execute("UPDATE players SET elo = ?, wins = wins + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        else:
            conn.execute("UPDATE players SET elo = ?, losses = losses + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        results.append({"user_id": p["user_id"], "username": p["username"], "elo_before": p["elo"], "elo_after": new_elo, "result": result})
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


def record_match(reported_by: int, map_name, winner_label: str, changes: list,
                 size_changes: list = (), score: tuple = None) -> int:
    """Logs a reported match and its per-player ELO deltas so it can be rewound later. Returns match_id."""
    conn = sqlite3.connect(DB_FILE)
    cur = conn.execute(
        "INSERT INTO matches (reported_at, reported_by, map_name, winner, undone) VALUES (?, ?, ?, ?, 0)",
        (datetime.now(timezone.utc).isoformat(), reported_by, map_name, winner_label),
    )
    match_id = cur.lastrowid
    if score:
        conn.execute("UPDATE matches SET score_a = ?, score_b = ? WHERE match_id = ?", (*score, match_id))
    for c in size_changes:
        conn.execute(
            "INSERT INTO rating_changes (match_id, user_id, size, elo_before, elo_after, result) VALUES (?, ?, ?, ?, ?, ?)",
            (match_id, c["user_id"], c["size"], c["elo_before"], c["elo_after"], c["result"]),
        )
    for c in changes:
        conn.execute(
            "INSERT INTO match_players (match_id, user_id, username, elo_before, elo_after, result) VALUES (?, ?, ?, ?, ?, ?)",
            (match_id, c["user_id"], c["username"], c["elo_before"], c["elo_after"], c["result"]),
        )
    conn.commit()
    conn.close()
    return match_id


def get_match_info(match_id: int):
    """Returns (reported_by, map_name, winner, undone) or None."""
    conn = sqlite3.connect(DB_FILE)
    row = conn.execute(
        "SELECT reported_by, map_name, winner, undone FROM matches WHERE match_id = ?", (match_id,)
    ).fetchone()
    conn.close()
    return row


def rewind_match(match_id: int):
    """
    Reverts a match's ELO effect on every player who was in it, by subtracting the
    original delta from each player's CURRENT elo (not resetting to the old value),
    so later matches aren't clobbered. Decrements wins/losses to match. Marks the
    match undone so it can't be rewound twice. Returns a list of (username, before, after).
    """
    conn = sqlite3.connect(DB_FILE)
    rows = conn.execute(
        "SELECT user_id, username, elo_before, elo_after, result FROM match_players WHERE match_id = ?",
        (match_id,),
    ).fetchall()
    results = []
    for user_id, username, elo_before, elo_after, result in rows:
        delta = elo_after - elo_before
        cur_row = conn.execute("SELECT elo FROM players WHERE user_id = ?", (user_id,)).fetchone()
        current_elo = cur_row[0] if cur_row else STARTING_ELO
        reverted_elo = max(100, current_elo - delta)
        if result == "win":
            conn.execute("UPDATE players SET elo = ?, wins = MAX(wins - 1, 0) WHERE user_id = ?", (reverted_elo, user_id))
        else:
            conn.execute("UPDATE players SET elo = ?, losses = MAX(losses - 1, 0) WHERE user_id = ?", (reverted_elo, user_id))
        results.append((username, current_elo, reverted_elo))
    for user_id, size, before, after, result in conn.execute(
        "SELECT user_id, size, elo_before, elo_after, result FROM rating_changes WHERE match_id = ?", (match_id,)
    ).fetchall():
        column = "wins" if result == "win" else "losses"
        conn.execute(
            f"UPDATE ratings SET elo = MAX(100, elo - ?), {column} = MAX({column} - 1, 0) WHERE user_id = ? AND size = ?",
            (after - before, user_id, size),
        )
    conn.execute("UPDATE matches SET undone = 1 WHERE match_id = ?", (match_id,))
    conn.commit()
    conn.close()
    return results


def snapshot_and_reset_season(label: str = None):
    """Saves the current standings as a closed season, then resets every player to starting ELO, 0W/0L."""
    conn = sqlite3.connect(DB_FILE)
    rows = conn.execute("SELECT user_id, username, elo, wins, losses FROM players ORDER BY elo DESC").fetchall()
    cur = conn.execute(
        "INSERT INTO season_history (ended_at, label) VALUES (?, ?)",
        (datetime.now(timezone.utc).isoformat(), label),
    )
    season_id = cur.lastrowid
    for rank, (user_id, username, elo_val, wins, losses) in enumerate(rows, start=1):
        conn.execute(
            "INSERT INTO season_results (season_id, user_id, username, final_elo, wins, losses, rank) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (season_id, user_id, username, elo_val, wins, losses, rank),
        )
    for size in range(1, 7):
        size_rows = conn.execute(
            "SELECT p.username, r.elo, r.wins, r.losses FROM ratings r JOIN players p USING (user_id) "
            "WHERE r.size = ? AND r.wins + r.losses > 0 ORDER BY r.elo DESC", (size,)
        ).fetchall()
        for rank, row in enumerate(size_rows, start=1):
            conn.execute("INSERT INTO season_size_results VALUES (?, ?, ?, ?, ?, ?, ?)", (season_id, size, *row, rank))
    conn.execute("DELETE FROM ratings")
    conn.execute("UPDATE players SET elo = ?, wins = 0, losses = 0", (STARTING_ELO,))
    conn.commit()
    conn.close()
    return season_id, rows


def get_season_results(season_id: int, limit: int = 10):
    """Returns ((ended_at, label), rows) or (None, None) if the season doesn't exist."""
    conn = sqlite3.connect(DB_FILE)
    info = conn.execute("SELECT ended_at, label FROM season_history WHERE season_id = ?", (season_id,)).fetchone()
    if info is None:
        conn.close()
        return None, None
    rows = conn.execute(
        "SELECT username, final_elo, wins, losses, rank FROM season_results WHERE season_id = ? ORDER BY rank LIMIT ?",
        (season_id, limit),
    ).fetchall()
    conn.close()
    return info, rows


def random_balanced_teams(players: list, previous: set = frozenset(), tolerance: int = 25) -> tuple:
    """
    A random split among the fairest ones: average ELO gap within `tolerance` of the best possible.
    players: list of (user_id, username, elo). previous: sets of user ids to avoid repeating.
    """
    size_a = (len(players) + 1) // 2
    splits = []
    for picked in combinations(range(len(players)), size_a):
        team_a = [players[i] for i in picked]
        team_b = [p for i, p in enumerate(players) if i not in picked]
        gap = abs(sum(p[2] for p in team_a) / len(team_a) - sum(p[2] for p in team_b) / len(team_b))
        splits.append((gap, team_a, team_b))
    best = min(gap for gap, _, _ in splits)
    fair = [s for s in splits if s[0] <= best + tolerance]
    fresh = [s for s in fair if frozenset(p[0] for p in s[1]) not in previous]
    _, team_a, team_b = random.choice(fresh or fair)
    return team_a, team_b


def balance_teams_by_elo(players: list) -> tuple:
    """
    players: list of dicts with at least 'elo'.
    Returns (team_a, team_b) with sizes differing by at most 1 and
    ELO totals balanced as closely as possible (greedy, highest ELO first).
    """
    n = len(players)
    max_a = -(-n // 2)  # ceil(n/2)
    max_b = n // 2       # floor(n/2)
    sorted_players = sorted(players, key=lambda p: p["elo"], reverse=True)
    team_a, team_b = [], []
    sum_a = sum_b = 0
    for p in sorted_players:
        can_a = len(team_a) < max_a
        can_b = len(team_b) < max_b
        if can_a and (not can_b or sum_a <= sum_b):
            team_a.append(p)
            sum_a += p["elo"]
        else:
            team_b.append(p)
            sum_b += p["elo"]
    return team_a, team_b


async def move_teams_to_voice(guild, team_a_tuples, team_b_tuples):
    """
    Moves any already-connected players into Team-A-VC / Team-B-VC voice channels.
    Discord's API can only move a member who is already in SOME voice channel —
    it can't pull someone into voice who isn't connected at all.
    team_a_tuples / team_b_tuples: list of (user_id, username).
    Returns (moved_count, notes) where notes explains anything skipped or failed.
    """
    if guild is None:
        return 0, ["No server context — can't move anyone."]

    vc_a = discord.utils.get(guild.voice_channels, name=TEAM_A_VC_NAME)
    vc_b = discord.utils.get(guild.voice_channels, name=TEAM_B_VC_NAME)
    notes = []
    if vc_a is None:
        notes.append(f"No voice channel named `{TEAM_A_VC_NAME}` found.")
    if vc_b is None:
        notes.append(f"No voice channel named `{TEAM_B_VC_NAME}` found.")

    moved = 0

    async def move_team(team_tuples, channel):
        nonlocal moved
        if channel is None:
            return
        for uid, name in team_tuples:
            member = guild.get_member(uid)
            if member is None:
                notes.append(f"{name} isn't in this server anymore — skipped.")
                continue
            if member.voice is None or member.voice.channel is None:
                notes.append(f"{name} isn't connected to voice — skipped.")
                continue
            if member.voice.channel.id == channel.id:
                continue  # already there
            try:
                await member.move_to(channel, reason="Team voice assignment")
                moved += 1
            except discord.Forbidden:
                notes.append(f"Missing permission to move {name} — the bot needs **Move Members**.")
            except discord.HTTPException as e:
                notes.append(f"Couldn't move {name}: {e}")

    await move_team(team_a_tuples, vc_a)
    await move_team(team_b_tuples, vc_b)
    return moved, notes


async def return_to_lobby_voice(guild, player_tuples):
    """
    Moves match players who are still in a team voice channel back to the lobby channel.
    Players who left voice or moved somewhere else are left alone.
    Returns (moved_count, notes).
    """
    if guild is None:
        return 0, ["No server context — can't move anyone."]

    lobby_vc = discord.utils.find(
        lambda c: c.name.lower() == LOBBY_VC_NAME.lower(), guild.voice_channels
    )
    if lobby_vc is None:
        return 0, [f"No voice channel named `{LOBBY_VC_NAME}` found."]

    team_vc_names = {TEAM_A_VC_NAME, TEAM_B_VC_NAME}
    moved = 0
    notes = []
    for uid, name in player_tuples:
        member = guild.get_member(uid)
        if member is None or member.voice is None or member.voice.channel is None:
            notes.append(f"{name} isn't connected to voice — skipped.")
            continue
        if member.voice.channel.name not in team_vc_names:
            continue  # already in General, or deliberately somewhere else
        try:
            await member.move_to(lobby_vc, reason="Return to lobby after match")
            moved += 1
        except discord.Forbidden:
            notes.append(f"Missing permission to move {name} — the bot needs **Move Members**.")
        except discord.HTTPException as e:
            notes.append(f"Couldn't move {name}: {e}")
    return moved, notes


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
        title=f"🎮 {len(team_a_data)}v{len(team_b_data)} Match",
        color=discord.Color.blurple(),
    )

    embed.add_field(name="🟦 Team A", value=a_lines, inline=True)
    embed.add_field(name="🟥 Team B", value=b_lines, inline=True)

    if rerolls:
        embed.add_field(name="Rerolls", value="\n".join(rerolls[-5:]), inline=True)  # last 5 only
    else:
        embed.add_field(name="​", value="​", inline=True)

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
        mark_map_used(winner)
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
        self.cancelled = False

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

    @discord.ui.button(label="🛑 Cancel Match", style=discord.ButtonStyle.danger, row=2)
    async def cancel_match(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.lobby.host_id:
            await interaction.response.send_message("Only the host can cancel.", ephemeral=True); return
        self.lobby.cancelled = True
        self.stop()
        for item in self.children:
            item.disabled = True
        embed = discord.Embed(
            title=f"🛑 Fixed Match Cancelled — {self.lobby.size}v{self.lobby.size}",
            description="The host cancelled this match before it started.",
            color=discord.Color.red(),
        )
        await interaction.response.edit_message(embed=embed, view=self)


async def launch_fixed_match(channel, lobby: FixedMatchLobby):
    team_a_data = [(uid, lobby.player_names.get(uid, str(uid)), get_size_rating(uid, lobby.player_names.get(uid, str(uid)), max(len(lobby.team_a), len(lobby.team_b)))["elo"]) for uid in lobby.team_a]
    team_b_data = [(uid, lobby.player_names.get(uid, str(uid)), get_size_rating(uid, lobby.player_names.get(uid, str(uid)), max(len(lobby.team_a), len(lobby.team_b)))["elo"]) for uid in lobby.team_b]

    await post_match(channel, lobby, team_a_data, team_b_data)


# ---------------------------------------------------------------------------
# ELO match — pick players from a dropdown, auto-balance by ELO, auto-start at 2 minutes
# ---------------------------------------------------------------------------

class EloMatchLobby:
    def __init__(self, size: int, host_id: int):
        self.size = size
        self.host_id = host_id
        self.players = []  # list of {"user_id", "username", "elo"}
        self.map_choice = None
        self.rerolls = []
        self.current_map = None
        self.started = False
        self.cancelled = False
        self.close_timestamp = int(datetime.now(timezone.utc).timestamp()) + ELOMATCH_DURATION_SECONDS

    def total_needed(self):
        return self.size * 2

    def has_player(self, user_id: int) -> bool:
        return any(p["user_id"] == user_id for p in self.players)

    def embed(self):
        embed = discord.Embed(title=f"⚔️ ELO Match — {self.size}v{self.size}", color=discord.Color.dark_gold())
        if self.players:
            lines = "\n".join(f"**{p['username']}** — {p['elo']} ELO" for p in self.players)
        else:
            lines = "_no players yet — pick them from the menu below_"
        embed.add_field(name=f"Players ({len(self.players)}/{self.total_needed()})", value=lines, inline=False)
        embed.description = (
            f"Teams auto-balance by ELO and the map locks in <t:{self.close_timestamp}:R> "
            f"(or sooner once the lobby fills)."
        )
        embed.set_footer(text="Select one or more members at once. Type in the menu to search.")
        return embed


class EloMatchView(discord.ui.View):
    def __init__(self, lobby: EloMatchLobby):
        super().__init__(timeout=ELOMATCH_DURATION_SECONDS)
        self.lobby = lobby
        self.message = None
        self._sync_player_select()

    def _closed(self) -> bool:
        return self.lobby.started or self.lobby.cancelled

    def _sync_player_select(self):
        """Caps how many members can be picked at once to the number of open slots."""
        open_slots = self.lobby.total_needed() - len(self.lobby.players)
        self.select_players.max_values = max(1, min(25, open_slots))

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="➕ Select players to add...",
        min_values=1,
        max_values=1,  # raised in _sync_player_select
        row=0,
    )
    async def select_players(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        await self.handle_add_players(interaction, select.values)

    async def handle_add_players(self, interaction: discord.Interaction, members: list):
        if self._closed():
            await interaction.response.send_message("This match is already closed.", ephemeral=True); return

        skipped = []
        added = 0
        for member in members:
            if member.bot:
                skipped.append(f"{member.display_name} is a bot.")
            elif not isinstance(member, discord.Member):
                skipped.append(f"{member.display_name} isn't in this server.")
            elif self.lobby.has_player(member.id):
                skipped.append(f"{member.display_name} is already in the lobby.")
            elif len(self.lobby.players) >= self.lobby.total_needed():
                skipped.append(f"{member.display_name} didn't fit — lobby is full.")
            else:
                p = get_size_rating(member.id, member.display_name, self.lobby.size)
                self.lobby.players.append({"user_id": member.id, "username": member.display_name, "elo": p["elo"]})
                added += 1

        full = len(self.lobby.players) >= self.lobby.total_needed()
        if full:
            # Mark started before any await so a second interaction can't start the match twice.
            self.lobby.started = True
            self.stop()
            for item in self.children:
                item.disabled = True
        else:
            self._sync_player_select()

        # Editing the message also clears the menu's previous selection.
        await interaction.response.edit_message(embed=self.lobby.embed(), view=self)
        if skipped:
            await interaction.followup.send("\n".join(f"- {s}" for s in skipped), ephemeral=True)
        if full:
            await self.start_match(interaction.channel)

    @discord.ui.button(label="🛑 Cancel Match", style=discord.ButtonStyle.danger, row=1)
    async def cancel_match(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.lobby.host_id:
            await interaction.response.send_message("Only the host can cancel.", ephemeral=True); return
        if self._closed():
            await interaction.response.send_message("This match is already closed.", ephemeral=True); return
        self.lobby.cancelled = True
        self.stop()
        for item in self.children:
            item.disabled = True
        embed = discord.Embed(
            title=f"🛑 ELO Match Cancelled — {self.lobby.size}v{self.lobby.size}",
            description="The host cancelled this match before it started.",
            color=discord.Color.red(),
        )
        await interaction.response.edit_message(embed=embed, view=self)

    async def on_timeout(self):
        if self._closed():
            return
        for item in self.children:
            item.disabled = True
        if len(self.lobby.players) < 2:
            if self.message:
                embed = discord.Embed(
                    title=f"🛑 ELO Match Cancelled — {self.lobby.size}v{self.lobby.size}",
                    description="Not enough players joined before the timer ran out.",
                    color=discord.Color.red(),
                )
                try:
                    await self.message.edit(embed=embed, view=self)
                except discord.HTTPException:
                    pass
            return
        if self.message:
            try:
                await self.message.edit(embed=self.lobby.embed(), view=self)
            except discord.HTTPException:
                pass
            await self.start_match(self.message.channel)

    async def start_match(self, channel):
        self.lobby.started = True
        # A lobby that starts short is rated as the size actually played.
        size = (len(self.lobby.players) + 1) // 2
        for p in self.lobby.players:
            p["elo"] = get_size_rating(p["user_id"], p["username"], size)["elo"]
        team_a, team_b = balance_teams_by_elo(self.lobby.players)

        team_a_data = [(p["user_id"], p["username"], p["elo"]) for p in team_a]
        team_b_data = [(p["user_id"], p["username"], p["elo"]) for p in team_b]

        await post_match(channel, self.lobby, team_a_data, team_b_data, content="⚔️ Lobby locked — teams balanced by ELO.")


# ---------------------------------------------------------------------------
# Posting a match, copying a match, bet entry
# ---------------------------------------------------------------------------

class CopiedLobby:
    def __init__(self, size: int, host_id: int):
        self.size = size
        self.host_id = host_id
        self.map_choice = None
        self.current_map = None
        self.rerolls = []


OPEN_MATCHES = []  # match views that can still be given a result, oldest first


async def post_match(channel, lobby, team_a_data, team_b_data, content=None):
    """Picks a map, saves the lineup and posts the match message with all its buttons."""
    lobby.map_choice = lobby.current_map = pick_random_map()
    team_a_tuples = [(uid, name) for uid, name, _ in team_a_data]
    team_b_tuples = [(uid, name) for uid, name, _ in team_b_data]
    view = MatchResultView(lobby, team_a_tuples, team_b_tuples, team_a_data, team_b_data)
    guild = getattr(channel, "guild", None)
    view.lineup_id = save_lineup(guild.id if guild else None, lobby.size, team_a_tuples, team_b_tuples)
    mentions = " ".join(f"<@{uid}>" for uid, _ in team_a_tuples + team_b_tuples)
    command = f"```/elomatch players: {mentions}```"  # copy, paste, send
    content = f"{content}\n{command}" if content else command
    view.message = await channel.send(content=content, embed=view.match_embed(), view=view)
    view.guild_id = guild.id if guild else None
    OPEN_MATCHES[:] = [v for v in OPEN_MATCHES if not (v.reported or v.cancelled)] + [view]


def find_open_match(guild_id, user_id: int):
    """The newest match in this server that the player is in and that has no result yet."""
    for view in reversed(OPEN_MATCHES):
        if view.guild_id == guild_id and view.is_participant(user_id) and not (view.reported or view.cancelled):
            return view
    return None


async def copy_match(channel, lineup, host_id: int, rebalance: bool = False):
    """Starts a new match from a saved lineup, using everyone's current ELO."""
    size, team_a, team_b = lineup
    played = max(len(team_a), len(team_b))
    load = lambda team: [(uid, name, get_size_rating(uid, name, played)["elo"]) for uid, name in team]
    team_a_data, team_b_data = load(team_a), load(team_b)
    if rebalance:
        players = [{"user_id": u, "username": n, "elo": e} for u, n, e in team_a_data + team_b_data]
        new_a, new_b = balance_teams_by_elo(players)
        unpack = lambda team: [(p["user_id"], p["username"], p["elo"]) for p in team]
        team_a_data, team_b_data = unpack(new_a), unpack(new_b)
    await post_match(channel, CopiedLobby(size, host_id), team_a_data, team_b_data)


class BetModal(discord.ui.Modal):
    amount_input = discord.ui.TextInput(label="Amount to bet", placeholder="e.g. 5000", max_length=12)

    def __init__(self, view, team: str):
        super().__init__(title=f"Bet on Team {team}")
        self.view_ref = view
        self.team = team
        self.bet_key = view.bet_key

    async def on_submit(self, interaction: discord.Interaction):
        if self.bet_key != self.view_ref.bet_key:
            await interaction.response.send_message("Teams were rerolled — press the bet button again.", ephemeral=True); return
        await self.view_ref.handle_bet(interaction, self.team, str(self.amount_input.value))


class ForceWinModal(discord.ui.Modal, title="Force Win (first to 3)"):
    score_a_input = discord.ui.TextInput(label="Team A score", placeholder="0-3", max_length=1)
    score_b_input = discord.ui.TextInput(label="Team B score", placeholder="0-3", max_length=1)

    def __init__(self, view):
        super().__init__()
        self.view_ref = view

    async def on_submit(self, interaction: discord.Interaction):
        await self.view_ref.handle_force_win(interaction, str(self.score_a_input.value), str(self.score_b_input.value))


class ReportScoreModal(discord.ui.Modal, title="Report Score"):
    score_a_input = discord.ui.TextInput(label="Team A score", placeholder="e.g. 5", max_length=2)
    score_b_input = discord.ui.TextInput(label="Team B score", placeholder="e.g. 1", max_length=2)

    def __init__(self, view):
        super().__init__()
        self.view_ref = view

    async def on_submit(self, interaction: discord.Interaction):
        await self.view_ref.handle_report_score(interaction, str(self.score_a_input.value), str(self.score_b_input.value))


# ---------------------------------------------------------------------------
# Match result view — with Reroll and Cancel buttons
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
        self.cancelled = False
        self.reroll_used = set()
        self.message = None
        self.lineup_id = None
        self.rematched = False
        self.bet_key = uuid.uuid4().hex
        self._set_odds()
        self.rematch.disabled = True  # enabled once this match is reported or cancelled

    def disable_match_buttons(self):
        """Closes the match, leaving Return to General and Rematch usable."""
        for item in self.children:
            if item is not self.return_to_general:
                item.disabled = True
        self.rematch.disabled = False

    def match_embed(self):
        embed = build_match_embed(
            self.lobby.size, self.team_a_data, self.team_b_data, self.lobby.current_map, self.lobby.rerolls or None
        )
        bets = get_bets(self.bet_key)
        total_a = sum(amount for _, team, amount, *_ in bets if team == "A")
        total_b = sum(amount for _, team, amount, *_ in bets if team == "B")
        embed.add_field(
            name="💰 Betting",
            value=(
                f"Closes <t:{self.bets_close}:R>\n"
                f"🟦 x{self.odds_a:.2f} · ${total_a:,} bet\n"
                f"🟥 x{self.odds_b:.2f} · ${total_b:,} bet"
            ),
            inline=False,
        )
        embed.set_footer(text=f"Lineup ID {self.lineup_id} — /copymatch lineup_id:{self.lineup_id} to play it again.")
        return embed

    def _bet_error(self, uid: int, team: str):
        if self.reported or self.cancelled:
            return "This match is already closed."
        if datetime.now(timezone.utc).timestamp() >= self.bets_close:
            return "Betting has closed for this match."
        own = self.team_a_tuples if team == "A" else self.team_b_tuples
        if self.is_participant(uid) and uid not in [x[0] for x in own]:
            return "Players can only bet on their own team."
        return None

    async def open_bet(self, interaction: discord.Interaction, team: str):
        error = self._bet_error(interaction.user.id, team)
        if error:
            await interaction.response.send_message(error, ephemeral=True); return
        await interaction.response.send_modal(BetModal(self, team))

    async def handle_bet(self, interaction: discord.Interaction, team: str, raw_amount: str):
        uid = interaction.user.id
        # Checked again: the match may have ended while the box was open.
        error = self._bet_error(uid, team)
        cleaned = raw_amount.strip().replace(",", "").lstrip("$")
        if not error and not (cleaned.isascii() and cleaned.isdigit() and int(cleaned) > 0):
            error = "Enter a whole number above 0."
        if not error:
            amount = int(cleaned)
            odds = self.odds_a if team == "A" else self.odds_b
            error = place_bet(self.bet_key, uid, team, amount, odds)
        if error:
            await interaction.response.send_message(error, ephemeral=True); return
        await interaction.response.edit_message(embed=self.match_embed(), view=self)
        await interaction.followup.send(
            f"Bet **${amount:,}** on Team {team} at x{odds:.2f}. A win returns **${round(amount * odds):,}**. "
            f"Balance: ${get_balance(uid):,}.",
            ephemeral=True,
        )

    async def on_timeout(self):
        if self.reported or self.cancelled:
            return
        self.cancelled = True
        refunded = refund_open_bets(self.bet_key)
        if refunded and self.message:
            try:
                await self.message.reply(f"⌛ No result was reported in time — {refunded} bet(s) refunded.")
            except discord.HTTPException:
                pass

    def is_participant(self, uid):
        return uid in [x[0] for x in self.team_a_tuples] or uid in [x[0] for x in self.team_b_tuples]

    @discord.ui.button(label="🔄 Reroll Map", style=discord.ButtonStyle.gray)
    async def reroll(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        is_owner = await bot.is_owner(interaction.user)
        if self.reported or self.cancelled:
            await interaction.response.send_message("This match is already closed.", ephemeral=True); return
        if not (is_owner or self.is_participant(uid)):
            await interaction.response.send_message("Only match participants can reroll.", ephemeral=True); return
        if not is_owner and uid in self.reroll_used:
            await interaction.response.send_message("You already used your reroll.", ephemeral=True); return
        self.reroll_used.add(uid)
        old_map = self.lobby.current_map["name"]
        new_map = pick_random_map(exclude=old_map)
        self.lobby.current_map = new_map
        self.lobby.map_choice = new_map
        name = interaction.user.display_name
        if not hasattr(self.lobby, 'rerolls') or self.lobby.rerolls is None:
            self.lobby.rerolls = []
        self.lobby.rerolls.append(f"@{name} skipped **{old_map}**")
        await interaction.response.edit_message(embed=self.match_embed(), view=self)

    @discord.ui.button(label="🔀 Reroll Teams", style=discord.ButtonStyle.gray, row=2)
    async def reroll_teams(self, interaction: discord.Interaction, button: discord.ui.Button):
        is_owner = await bot.is_owner(interaction.user)
        if not is_owner:
            await interaction.response.send_message("Only the bot owner can reroll teams.", ephemeral=True); return
        if self.reported or self.cancelled:
            await interaction.response.send_message("This match is already closed.", ephemeral=True); return
        refunded = self.shuffle_teams(interaction.guild.id if interaction.guild else None)
        await interaction.response.edit_message(embed=self.match_embed(), view=self)
        if refunded:
            await interaction.followup.send(f"🔀 Teams rerolled — {refunded} bet(s) refunded. Betting has reopened.")

    def shuffle_teams(self, guild_id) -> int:
        """Random new split with the same team sizes. Returns how many bets were refunded."""
        players = self.team_a_data + self.team_b_data
        size_a = len(self.team_a_data)
        ids = lambda team: frozenset(p[0] for p in team)
        current = {ids(self.team_a_data), ids(self.team_b_data)}
        for _ in range(100):
            random.shuffle(players)
            if ids(players[:size_a]) not in current:
                break
        else:  # 1v1: the only other option is swapping sides
            players = self.team_b_data + self.team_a_data
            size_a = len(self.team_b_data)
        self.team_a_data, self.team_b_data = players[:size_a], players[size_a:]
        self.team_a_tuples = [(uid, name) for uid, name, _ in self.team_a_data]
        self.team_b_tuples = [(uid, name) for uid, name, _ in self.team_b_data]

        # Old bets were on different teams: refund them and open a fresh betting round.
        refunded = refund_open_bets(self.bet_key)
        self.bet_key = uuid.uuid4().hex
        self._set_odds()
        self.lineup_id = save_lineup(guild_id, self.lobby.size, self.team_a_tuples, self.team_b_tuples)
        return refunded

    def _set_odds(self):
        self.bets_close = int(datetime.now(timezone.utc).timestamp()) + BET_WINDOW_SECONDS
        avg = lambda team: sum(e for _, _, e in team) / len(team)
        self.odds_a, self.odds_b = calculate_odds(avg(self.team_a_data), avg(self.team_b_data))
        self.bet_a.label = f"💰 Bet Team A (x{self.odds_a:.2f})"
        self.bet_b.label = f"💰 Bet Team B (x{self.odds_b:.2f})"

    @discord.ui.button(label="🟦 Team A Won", style=discord.ButtonStyle.blurple)
    async def team_a_won(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.finalize(interaction, True)

    @discord.ui.button(label="🟥 Team B Won", style=discord.ButtonStyle.red)
    async def team_b_won(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.finalize(interaction, False)

    @discord.ui.button(label="🔊 Move to VC", style=discord.ButtonStyle.secondary, row=1)
    async def move_to_vc(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.is_participant(interaction.user.id):
            await interaction.response.send_message("Only match participants can trigger this.", ephemeral=True); return
        await interaction.response.defer(ephemeral=True, thinking=True)
        moved, notes = await move_teams_to_voice(interaction.guild, self.team_a_tuples, self.team_b_tuples)
        msg = f"Moved {moved} player(s)." if moved else "Nobody was moved."
        if notes:
            msg += "\n" + "\n".join(f"- {n}" for n in notes)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="🛑 Cancel Match", style=discord.ButtonStyle.danger, row=1)
    async def cancel_match(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.reported or self.cancelled:
            await interaction.response.send_message("This match is already closed.", ephemeral=True); return
        if not (self.is_participant(interaction.user.id) or interaction.user.id == self.lobby.host_id
                or interaction.user.guild_permissions.manage_guild):
            await interaction.response.send_message("Only participants, the host or a moderator can cancel.", ephemeral=True); return
        # With money on the line, a losing player must not be able to cancel to get a refund.
        if get_bets(self.bet_key) and not (
            interaction.user.id == self.lobby.host_id or interaction.user.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                "Bets are placed — only the host or a moderator (Manage Server) can cancel.", ephemeral=True
            ); return
        self.cancelled = True
        refund_open_bets(self.bet_key)
        self.disable_match_buttons()
        embed = discord.Embed(
            title="🛑 Match Cancelled",
            description="No result was reported — ELO is unchanged and any bets are refunded.",
            color=discord.Color.red(),
        )
        embed.set_footer(text=f"Lineup ID {self.lineup_id} — /copymatch lineup_id:{self.lineup_id} to play it again.")
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="↩️ Return to General", style=discord.ButtonStyle.secondary, row=1)
    async def return_to_general(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if not (self.is_participant(uid) or uid == self.lobby.host_id):
            await interaction.response.send_message("Only match participants or the host can trigger this.", ephemeral=True); return
        await interaction.response.defer(ephemeral=True, thinking=True)
        moved, notes = await return_to_lobby_voice(interaction.guild, self.team_a_tuples + self.team_b_tuples)
        msg = f"Moved {moved} player(s) to `{LOBBY_VC_NAME}`." if moved else "Nobody was moved."
        if notes:
            msg += "\n" + "\n".join(f"- {n}" for n in notes)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="🔁 Rematch", style=discord.ButtonStyle.success, row=1)
    async def rematch(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if not (self.is_participant(uid) or uid == self.lobby.host_id):
            await interaction.response.send_message("Only match participants or the host can rematch.", ephemeral=True); return
        if self.rematched or not (self.reported or self.cancelled):
            await interaction.response.send_message("A rematch isn't available.", ephemeral=True); return
        self.rematched = True  # set before any await so double clicks can't start two matches
        button.disabled = True
        await interaction.response.edit_message(view=self)
        await copy_match(interaction.channel, (self.lobby.size, self.team_a_tuples, self.team_b_tuples), uid)

    @discord.ui.button(label="💰 Bet Team A", style=discord.ButtonStyle.blurple, row=2)
    async def bet_a(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_bet(interaction, "A")

    @discord.ui.button(label="💰 Bet Team B", style=discord.ButtonStyle.red, row=2)
    async def bet_b(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.open_bet(interaction, "B")

    def _report_error(self, interaction: discord.Interaction):
        if self.reported or self.cancelled:
            return "This match is already closed."
        if not self.is_participant(interaction.user.id):
            return "Only match participants can report."
        return None

    @discord.ui.button(label="📝 Report Score", style=discord.ButtonStyle.secondary, row=2)
    async def report_score(self, interaction: discord.Interaction, button: discord.ui.Button):
        error = self._report_error(interaction)
        if error:
            await interaction.response.send_message(error, ephemeral=True); return
        await interaction.response.send_modal(ReportScoreModal(self))

    async def handle_report_score(self, interaction: discord.Interaction, raw_a: str, raw_b: str):
        error = self._report_error(interaction)
        a, b = raw_a.strip(), raw_b.strip()
        if not error and not all(x.isascii() and x.isdigit() for x in (a, b)):
            error = "Scores must be whole numbers, e.g. 5 and 1."
        if not error and int(a) == int(b):
            error = "Scores can't be tied — one team has to win."
        if error:
            await interaction.response.send_message(error, ephemeral=True); return
        await self.finalize(interaction, int(a) > int(b), score=(int(a), int(b)))

    def _force_error(self, interaction: discord.Interaction):
        if self.reported or self.cancelled:
            return "This match is already closed."
        if interaction.user.guild_permissions.manage_guild:
            return None
        if interaction.user.id != self.lobby.host_id:
            return "Only the host or a moderator (Manage Server) can force a win."
        if any(bet[0] == interaction.user.id for bet in get_bets(self.bet_key)):
            return "You bet on this match, so a moderator has to force the win."
        return None

    @discord.ui.button(label="⚡ Force Win", style=discord.ButtonStyle.success, row=0)
    async def force_win(self, interaction: discord.Interaction, button: discord.ui.Button):
        error = self._force_error(interaction)
        if error:
            await interaction.response.send_message(error, ephemeral=True); return
        await interaction.response.send_modal(ForceWinModal(self))

    async def handle_force_win(self, interaction: discord.Interaction, raw_a: str, raw_b: str):
        error = self._force_error(interaction)
        valid = [str(n) for n in range(WIN_SCORE + 1)]
        a, b = raw_a.strip(), raw_b.strip()
        if not error and not (a in valid and b in valid and [a, b].count(str(WIN_SCORE)) == 1):
            error = "Invalid score. One team needs exactly 3 and the other 0, 1 or 2 (e.g. 3 and 1)."
        if error:
            await interaction.response.send_message(error, ephemeral=True); return
        await self.finalize(interaction, int(a) == WIN_SCORE, score=(int(a), int(b)), forced=True)

    async def finalize(self, interaction: discord.Interaction, team_a_won: bool, score: tuple = None,
                       forced: bool = False):
        if self.reported or self.cancelled:
            await interaction.response.send_message("This match is already closed.", ephemeral=True); return
        # Force Win does its own permission check (host or moderator).
        if not forced and not self.is_participant(interaction.user.id):
            await interaction.response.send_message("Only match participants can report.", ephemeral=True); return
        embed = self.apply_result(interaction.user.id, team_a_won, score)
        await interaction.response.edit_message(embed=embed, view=self)

    def apply_result(self, reported_by: int, team_a_won: bool, score: tuple = None) -> discord.Embed:
        """Closes the match: updates ELO, settles bets, pays rewards. Returns the result embed."""
        self.reported = True
        self.disable_match_buttons()
        changes = update_team_elo(self.team_a_tuples, self.team_b_tuples, team_a_won)
        winner_label = "🟦 Team A" if team_a_won else "🟥 Team B"
        map_name = self.lobby.map_choice["name"] if self.lobby.map_choice else "Unknown"
        size = max(len(self.team_a_tuples), len(self.team_b_tuples))
        size_changes = update_size_elo(self.team_a_tuples, self.team_b_tuples, team_a_won, size)
        match_id = record_match(reported_by, map_name, winner_label, changes, size_changes, score)
        settle_bets(self.bet_key, "A" if team_a_won else "B", match_id)
        lines = [f"**Winner: {winner_label}** on {map_name}"]
        if score:
            lines.append(f"🟦 Team A **{score[0]} pts** — **{score[1]} pts** Team B 🟥")
        overall = {c["user_id"]: c for c in changes}
        fmt = lambda c: f"{c['elo_before']} → **{c['elo_after']}** ({c['elo_after'] - c['elo_before']:+})"
        lines.append("")
        for c in size_changes:
            lines.append(f"{c['username']}: {size}v{size} {fmt(c)} · overall {fmt(overall[c['user_id']])}")
        bets = get_bets(self.bet_key)
        winners = [uid for uid, _ in (self.team_a_tuples if team_a_won else self.team_b_tuples)]
        lost_pool = sum(amount for _, _, amount, _, _, status in bets if status == "lost")
        rewards = pay_match_rewards(match_id, winners, lost_pool)
        lines += ["", "**🏆 Winner rewards**"]
        for uid, (bonus, cut) in rewards.items():
            extra = f" + ${cut:,} from losing bets" if cut else ""
            lines.append(f"<@{uid}> +${bonus:,}{extra}")
        if bets:
            lines += ["", "**💰 Bets**"]
            for uid, team, amount, odds, payout, status in bets[:20]:
                outcome = f"won **${payout - amount:,}**" if status == "won" else f"lost **${amount:,}**"
                lines.append(f"<@{uid}> {outcome} (Team {team})")
            if len(bets) > 20:
                lines.append(f"…and {len(bets) - 20} more.")
        embed = discord.Embed(title="📊 Match Result", description="\n".join(lines), color=discord.Color.gold())
        embed.set_footer(
            text=f"Match ID {match_id} — /rewindmatch match_id:{match_id} to correct. "
                 f"Lineup ID {self.lineup_id} — /copymatch to replay."
        )
        return embed


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

@bot.event
async def setup_hook():
    try:
        import PIL  # noqa: F401
    except ImportError:
        print("Pillow isn't installed, so brackets will be shown as text. Run: pip install pillow")
    # Runs once per launch. Back up before init_db can change anything.
    os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
    backup_db()
    # Match buttons don't survive a restart, so refund anything left open.
    init_db()
    refunded = refund_open_bets()
    if refunded:
        print(f"Refunded {refunded} unsettled bet(s) from before the restart.")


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


match_group = app_commands.Group(name="match", description="Create fixed team matches")


@match_group.command(name="fixed", description="Assign players to teams manually — map picked randomly on start.")
@app_commands.describe(size="Players per team (1–6)")
@app_commands.choices(size=SIZE_CHOICES)
async def match_fixed(interaction: discord.Interaction, size: app_commands.Choice[int]):
    lobby = FixedMatchLobby(size.value, interaction.user.id)
    lobby.team_a.append(interaction.user.id)
    lobby.player_names[interaction.user.id] = interaction.user.display_name
    view = FixedMatchView(lobby)
    await interaction.response.send_message(embed=lobby.embed(), view=view)


bot.tree.add_command(match_group)


def parse_player_ids(text: str) -> list:
    """User ids from pasted mentions, in order, without repeats. Any other text is ignored."""
    return list(dict.fromkeys(int(x) for x in re.findall(r"<@!?(\d+)>", text)))


async def start_pasted_match(interaction: discord.Interaction, text: str, size: int = None):
    async def fail(message):
        await interaction.response.send_message(message, ephemeral=True)

    guild = interaction.guild
    if guild is None:
        return await fail("Use this in a server.")
    members = []
    for uid in parse_player_ids(text):
        member = guild.get_member(uid)
        if member is None or member.bot:
            return await fail(f"<@{uid}> is a bot or isn't in this server.")
        members.append(member)

    needed = size * 2 if size else len(members)
    if len(members) < max(needed, 2):
        return await fail(f"Not enough players: got {len(members)}, need {max(needed, 2)}. Paste mentions like @name @name.")
    if needed > 12:
        return await fail("The biggest match is 6v6 (12 players). Add a size to pick from a larger group.")

    picked = random.sample(members, needed)  # extra players sit out at random
    team_size = (needed + 1) // 2
    rated = [(m.id, m.display_name, get_size_rating(m.id, m.display_name, team_size)["elo"]) for m in picked]
    team_a, team_b = random_balanced_teams(rated)

    sitting = [m.display_name for m in members if m not in picked]
    note = f" Sitting out: {', '.join(sitting)}." if sitting else ""
    await interaction.response.send_message(f"🎲 Making teams.{note}", ephemeral=True)
    await post_match(interaction.channel, CopiedLobby(team_size, interaction.user.id), team_a, team_b)


@bot.tree.command(name="elomatch", description="Paste players for instant shuffled teams, or pick a size to use the menu.")
@app_commands.describe(
    size="Players per team (needed for the menu; optional with pasted players)",
    players="Paste or type @mentions to start straight away",
)
@app_commands.choices(size=SIZE_CHOICES)
async def elomatch(interaction: discord.Interaction, size: app_commands.Choice[int] = None, players: str = None):
    if players:
        await start_pasted_match(interaction, players, size.value if size else None); return
    if size is None:
        await interaction.response.send_message("Choose a size, or paste @mentions into players.", ephemeral=True); return
    lobby = EloMatchLobby(size.value, interaction.user.id)
    view = EloMatchView(lobby)
    await interaction.response.send_message(embed=lobby.embed(), view=view)
    view.message = await interaction.original_response()


# ---------------------------------------------------------------------------
# Tournament brackets (single elimination)
# ---------------------------------------------------------------------------

MAX_BRACKET_TEAMS = 16
MAX_TEAM_NAME = 30


def seed_order(size: int) -> list:
    """Standard bracket seeding, e.g. 8 -> [1, 8, 4, 5, 2, 7, 3, 6]. Top seeds get the byes."""
    order = [1]
    while len(order) < size:
        total = len(order) * 2 + 1
        order = [x for seed in order for x in (seed, total - seed)]
    return order


def round_name(r: int, total_rounds: int) -> str:
    left = total_rounds - r
    return {1: "🏆 Final", 2: "Semifinals", 3: "Quarterfinals"}.get(left, f"Round {r + 1}")


def make_teams(players: list, size: int) -> list:
    """Chunks players (in order) into teams of `size`. Leftover players are not placed."""
    teams, used = [], set()
    for k in range(0, len(players) // size * size, size):
        members = players[k:k + size]
        base = f"Team {members[0][1]}"[:MAX_TEAM_NAME - 3]
        name, n = base, 2
        while name in used:
            name, n = f"{base} {n}", n + 1
        used.add(name)
        teams.append({"name": name, "members": members, "captain": members[0][0]})
    return teams


class Bracket:
    def __init__(self, teams: list):
        self.teams = teams
        n = len(teams)
        size = 1
        while size < n:
            size *= 2
        slots = [None if seed > n else seed - 1 for seed in seed_order(size)]
        self.rounds = [[{"a": slots[i], "b": slots[i + 1], "winner": None} for i in range(0, size, 2)]]
        while len(self.rounds[-1]) > 1:
            self.rounds.append([{"a": None, "b": None, "winner": None} for _ in range(len(self.rounds[-1]) // 2)])
        self.history = []  # (round, match) in the order results were entered
        for i, match in enumerate(self.rounds[0]):
            if match["b"] is None:  # bye: the team moves on automatically
                match["winner"] = match["a"]
                self._send_winner(0, i)

    def _send_winner(self, r: int, i: int):
        if r + 1 < len(self.rounds):
            self.rounds[r + 1][i // 2]["a" if i % 2 == 0 else "b"] = self.rounds[r][i]["winner"]

    def ready(self) -> list:
        return [(r, i, m) for r, rnd in enumerate(self.rounds) for i, m in enumerate(rnd)
                if m["a"] is not None and m["b"] is not None and m["winner"] is None]

    def report(self, r: int, i: int, team: int) -> bool:
        m = self.rounds[r][i]
        if m["winner"] is not None or m["a"] is None or m["b"] is None or team not in (m["a"], m["b"]):
            return False
        m["winner"] = team
        self._send_winner(r, i)
        self.history.append((r, i))
        return True

    def undo(self):
        if not self.history:
            return None
        r, i = self.history.pop()
        self.rounds[r][i]["winner"] = None
        self._send_winner(r, i)
        return r, i

    def champion(self):
        return self.rounds[-1][0]["winner"]

    def name(self, idx, empty="TBD") -> str:
        return self.teams[idx]["name"] if idx is not None else empty

    def embed(self, size: int, ended: bool = False, with_image: bool = False) -> discord.Embed:
        champ = self.champion()
        title = f"🏆 {self.name(champ)} wins the bracket!" if champ is not None else f"🏁 {size}v{size} Bracket"
        if ended and champ is None:
            title += " (ended)"
        embed = discord.Embed(title=title, color=discord.Color.gold() if champ is not None else discord.Color.blurple())
        embed.description = "\n".join(
            f"**{t['name']}** — " + " ".join(f"<@{uid}>" for uid, _ in t["members"]) for t in self.teams
        )
        if with_image:
            embed.set_image(url="attachment://bracket.png")
        else:  # text fallback when Pillow isn't installed
            for r, rnd in enumerate(self.rounds):
                lines = []
                for i, m in enumerate(rnd):
                    a, b = self.name(m["a"]), self.name(m["b"], "BYE" if r == 0 else "TBD")
                    if r == 0 and m["b"] is None:
                        lines.append(f"`M{i + 1}` {a} — bye ➜")
                    elif m["winner"] is None:
                        lines.append(f"`M{i + 1}` {a} vs {b}")
                    elif m["winner"] == m["a"]:
                        lines.append(f"`M{i + 1}` **{a}** ✅ vs ~~{b}~~")
                    else:
                        lines.append(f"`M{i + 1}` ~~{a}~~ vs **{b}** ✅")
                embed.add_field(name=round_name(r, len(self.rounds)), value="\n".join(lines), inline=False)
        embed.set_footer(text="Click Win under a team to move it to the next round.")
        return embed


# --- image rendering -------------------------------------------------------

def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    for name in (("DejaVuSans-Bold.ttf", "arialbd.ttf") if bold else ("DejaVuSans.ttf", "arial.ttf")):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _text_size(draw, text, font):
    try:
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        return right - left, bottom - top, left, top
    except AttributeError:  # very old Pillow
        w, h = draw.textsize(text, font=font)
        return w, h, 0, 0


def _put_centered(draw, cx, cy, text, font, fill):
    w, h, left, top = _text_size(draw, text, font)
    draw.text((cx - w / 2 - left, cy - h / 2 - top), text, font=font, fill=fill)


def render_bracket(bracket: Bracket) -> io.BytesIO:
    """
    Draws a two-sided bracket: the first half of the teams on the left, the second half on the right,
    both feeding the finalists in the middle, with the champion underneath.
    """
    from PIL import Image, ImageDraw, ImageOps
    BAR_W, BAR_H, GAP, SP, PAD, TOP, CENTER_GAP = 150, 26, 30, 36, 24, 24, 26
    rounds = bracket.rounds
    R = len(rounds)
    side_cols = R - 1                          # columns on each side, not counting the finalist bars
    step = BAR_W + GAP
    width = 2 * PAD + 2 * side_cols * step + 2 * BAR_W + CENTER_GAP
    col0_h = (len(rounds[0]) * SP) if R > 1 else SP

    def half(c, side):  # matches of round c that belong to this side
        rnd = rounds[c]
        return rnd[side * (len(rnd) // 2):(side + 1) * (len(rnd) // 2)]

    # slots[side][c] = [(team index or None, the match it plays in, "a"/"b")]
    slots = [[[(m[k], m, k) for m in half(c, side) for k in ("a", "b")] for c in range(side_cols)] for side in (0, 1)]
    ys = [TOP + (j + 0.5) * SP for j in range(len(slots[0][0]))] if side_cols else []
    col_y = [ys]
    for c in range(1, side_cols):
        prev = col_y[-1]
        col_y.append([(prev[2 * j] + prev[2 * j + 1]) / 2 for j in range(len(prev) // 2)])
    final = rounds[-1][0]
    if side_cols:
        last = col_y[-1]
        final_y = (last[0] + last[1]) / 2
    else:
        final_y = TOP + SP / 2
    champ_y = final_y + 66
    height = int(max(TOP + col0_h, champ_y + BAR_H) + PAD)

    img = Image.new("RGB", (width, height), (24, 24, 27))
    try:  # soft dark gradient, lighter in the middle
        gradient = Image.radial_gradient("L").resize((width, height))
        img = ImageOps.colorize(gradient, black=(62, 62, 66), white=(10, 10, 12)).convert("RGB")
    except Exception:
        pass
    draw = ImageDraw.Draw(img)
    font, bold = _font(13), _font(13, True)
    line = (235, 235, 240)

    def fit(text, f, max_w):
        if _text_size(draw, text, f)[0] <= max_w:
            return text
        while text and _text_size(draw, text + "…", f)[0] > max_w:
            text = text[:-1]
        return text + "…"

    def bar(x, cy, idx, match, empty_label, gold=False):
        box = [x, cy - BAR_H / 2, x + BAR_W, cy + BAR_H / 2]
        if idx is None:
            draw.rounded_rectangle(box, radius=5, fill=(34, 35, 39), outline=(105, 108, 118))
            _put_centered(draw, x + BAR_W / 2, cy, empty_label, font, (120, 123, 132))
            return
        lost = match is not None and match["winner"] is not None and match["winner"] != idx
        fill, text_color, f = ((255, 255, 255), (20, 20, 24), bold) if not lost else ((84, 86, 93), (168, 170, 176), font)
        if gold:
            fill, text_color, f = (255, 214, 10), (30, 24, 0), bold
        draw.rounded_rectangle(box, radius=5, fill=fill)
        _put_centered(draw, x + BAR_W / 2, cy, fit(bracket.name(idx), f, BAR_W - 14), f, text_color)

    def x_of(side, c):  # left edge of a bar in side column c
        return PAD + c * step if side == 0 else width - PAD - BAR_W - c * step

    for side in (0, 1):
        for c in range(side_cols):
            for j, (idx, match, _) in enumerate(slots[side][c]):
                cy = col_y[c][j]
                bar(x_of(side, c), cy, idx, match, "BYE" if c == 0 else "")
                # connector: pair of bars -> the bar in the next column
                if j % 2 == 0:
                    nxt_y = (col_y[c][j] + col_y[c][j + 1]) / 2
                    edge = x_of(side, c) + (BAR_W if side == 0 else 0)
                    direction = 1 if side == 0 else -1
                    mid = edge + direction * GAP / 2
                    far = x_of(side, c + 1) + (0 if side == 0 else BAR_W)
                    for y in (col_y[c][j], col_y[c][j + 1]):
                        draw.line([(edge, y), (mid, y)], fill=line, width=2)
                    draw.line([(mid, col_y[c][j]), (mid, col_y[c][j + 1])], fill=line, width=2)
                    draw.line([(mid, nxt_y), (far, nxt_y)], fill=line, width=2)

    left_x, right_x = x_of(0, side_cols), x_of(1, side_cols)
    bar(left_x, final_y, final["a"], final, "TBD")
    bar(right_x, final_y, final["b"], final, "TBD")
    mid_x = width / 2
    draw.line([(left_x + BAR_W, final_y), (right_x, final_y)], fill=line, width=2)
    draw.line([(mid_x, final_y), (mid_x, champ_y - BAR_H / 2 - 3)], fill=line, width=2)
    champ = bracket.champion()
    cx = mid_x - (BAR_W + 24) / 2
    box = [cx, champ_y - BAR_H / 2 - 3, cx + BAR_W + 24, champ_y + BAR_H / 2 + 3]
    if champ is None:
        draw.rounded_rectangle(box, radius=6, fill=(34, 35, 39), outline=(105, 108, 118))
        _put_centered(draw, mid_x, champ_y, "CHAMPION", font, (120, 123, 132))
    else:
        draw.rounded_rectangle(box, radius=6, fill=(255, 214, 10))
        _put_centered(draw, mid_x, champ_y, fit(bracket.name(champ), bold, BAR_W + 8), bold, (30, 24, 0))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


async def can_manage_bracket(interaction: discord.Interaction, host_id: int) -> bool:
    user = interaction.user
    return (
        user.id == host_id
        or (interaction.guild is not None and user.guild_permissions.manage_guild)
        or await bot.is_owner(user)
    )


class BracketView(discord.ui.View):
    def __init__(self, bracket: Bracket, host_id: int, size: int):
        super().__init__(timeout=None)
        self.bracket = bracket
        self.host_id = host_id
        self.size = size
        self.ended = False
        self.rebuild()

    def rebuild(self):
        """Win buttons for up to 4 ready matches, a menu if there are more."""
        self.clear_items()
        b = self.bracket
        ready = [] if self.ended else b.ready()
        if ready and len(ready) <= 4:
            for n, (r, i, m) in enumerate(ready):
                for side in ("a", "b"):
                    button = discord.ui.Button(
                        label=f"M{i + 1} ✅ {b.name(m[side])}"[:80], style=discord.ButtonStyle.success, row=n // 2)
                    button.callback = (lambda inter, v=f"{r}:{i}:{m[side]}": self.on_win(inter, v))
                    self.add_item(button)
        elif ready:
            options = []
            for r, i, m in ready:
                for side, other in (("a", "b"), ("b", "a")):
                    options.append(discord.SelectOption(
                        label=f"{b.name(m[side])} wins — {round_name(r, len(b.rounds))} M{i + 1}"[:100],
                        value=f"{r}:{i}:{m[side]}", description=f"vs {b.name(m[other])}"[:100]))
            select = discord.ui.Select(placeholder="Pick the winner of a match...", options=options[:25], row=0)
            select.callback = lambda inter: self.on_win(inter, inter.data["values"][0])
            self.add_item(select)
        undo = discord.ui.Button(label="↩️ Undo last result", style=discord.ButtonStyle.secondary,
                                 disabled=self.ended or not b.history, row=4)
        undo.callback = self.on_undo
        self.add_item(undo)
        if not self.ended and b.champion() is None:
            end = discord.ui.Button(label="🛑 End Bracket", style=discord.ButtonStyle.danger, row=4)
            end.callback = self.on_end
            self.add_item(end)

    async def push(self, interaction: discord.Interaction, ended: bool = False):
        """Redraws the bracket image and buttons on the message."""
        reason = None
        try:
            file = discord.File(render_bracket(self.bracket), filename="bracket.png")
        except Exception as e:  # Pillow missing or a drawing problem: fall back to text
            file, reason = None, f"{type(e).__name__}: {e}"
            print(f"Bracket image failed ({reason}). If Pillow is missing, run: python -m pip install pillow")
        embed = self.bracket.embed(self.size, ended, with_image=file is not None)
        if reason:
            embed.set_footer(text=f"⚠️ Image unavailable — {reason}"[:200] + "\nInstall with: python -m pip install pillow")
        await interaction.response.edit_message(embed=embed, view=self, attachments=[file] if file else [])

    async def on_win(self, interaction: discord.Interaction, value: str):
        r, i, team = (int(x) for x in value.split(":"))
        match = self.bracket.rounds[r][i]
        playing = {uid for idx in (match["a"], match["b"]) if idx is not None
                   for uid, _ in self.bracket.teams[idx]["members"]}
        if not (interaction.user.id in playing or await can_manage_bracket(interaction, self.host_id)):
            await interaction.response.send_message(
                "Only players in that match, the host or a moderator can report it.", ephemeral=True); return
        if self.ended or not self.bracket.report(r, i, team):
            await interaction.response.send_message("That match was already reported.", ephemeral=True); return
        self.rebuild()
        await self.push(interaction)
        champ = self.bracket.champion()
        if champ is not None:
            info = self.bracket.teams[champ]
            await interaction.followup.send(
                f"🏆 **{info['name']}** won the bracket! " + " ".join(f"<@{uid}>" for uid, _ in info["members"]))

    async def on_undo(self, interaction: discord.Interaction):
        if not await can_manage_bracket(interaction, self.host_id):
            await interaction.response.send_message("Only the host or a moderator can undo.", ephemeral=True); return
        self.bracket.undo()
        self.rebuild()
        await self.push(interaction)

    async def on_end(self, interaction: discord.Interaction):
        if not await can_manage_bracket(interaction, self.host_id):
            await interaction.response.send_message("Only the host or a moderator can end it.", ephemeral=True); return
        self.ended = True
        self.rebuild()
        self.stop()
        await self.push(interaction, ended=True)


# --- team lobby ------------------------------------------------------------

class TeamNameModal(discord.ui.Modal):
    def __init__(self, title: str, on_name, default: str = ""):
        super().__init__(title=title)
        self.on_name = on_name
        self.name_input = discord.ui.TextInput(
            label="Team name", placeholder="e.g. Night Owls", default=default, max_length=MAX_TEAM_NAME)
        self.add_item(self.name_input)

    async def on_submit(self, interaction: discord.Interaction):
        await self.on_name(interaction, str(self.name_input.value))


class BracketLobbyView(discord.ui.View):
    def __init__(self, size: int, host_id: int, teams: list = None):
        super().__init__(timeout=1800)
        self.size = size
        self.host_id = host_id
        self.teams = list(teams or [])  # {"name", "members": [(uid, name)], "captain": uid}
        self.message = None
        self.locked = False
        self.rebuild()

    # -- helpers
    def team_of(self, uid: int):
        return next((t for t in self.teams if any(u == uid for u, _ in t["members"])), None)

    def find_team(self, name: str):
        return next((t for t in self.teams if t["name"] == name), None)

    def name_taken(self, name: str, ignore=None) -> bool:
        return any(t["name"].lower() == name.lower() for t in self.teams if t is not ignore)

    def embed(self) -> discord.Embed:
        embed = discord.Embed(title=f"🏁 {self.size}v{self.size} Bracket — setup", color=discord.Color.dark_gold())
        lines = []
        for n, t in enumerate(self.teams, start=1):
            members = " ".join(f"<@{uid}>" for uid, _ in t["members"]) or "_empty_"
            lines.append(f"`{n}.` **{t['name']}** ({len(t['members'])}/{self.size}) — {members}")
        embed.description = "\n".join(lines) or "_No teams yet — press **Create Team** to name yours._"
        full = sum(1 for t in self.teams if len(t["members"]) == self.size)
        embed.add_field(
            name="Status",
            value=f"{len(self.teams)} team(s), {full} full · need 2–{MAX_BRACKET_TEAMS} full teams to lock",
            inline=False,
        )
        embed.set_footer(text="Create Team to name yours, then pick it in the menu to add players or join.")
        return embed

    def rebuild(self):
        self.clear_items()
        if self.locked:
            return
        if self.teams:
            options = [
                discord.SelectOption(label=f"{t['name']} ({len(t['members'])}/{self.size})"[:100], value=t["name"])
                for t in self.teams[:25]
            ]
            select = discord.ui.Select(placeholder="✏️ Pick a team to add players, rename or join...",
                                       options=options, row=0)
            select.callback = lambda inter: self.on_team_pick(inter, inter.data["values"][0])
            self.add_item(select)
        for label, style, callback, row in (
            ("➕ Create Team", discord.ButtonStyle.blurple, self.on_create, 1),
            ("🎲 Shuffle Players", discord.ButtonStyle.gray, self.on_shuffle_players, 1),
            ("🎲 Shuffle Seeding", discord.ButtonStyle.gray, self.on_shuffle_seeding, 1),
            ("🔒 Lock Bracket", discord.ButtonStyle.green, self.on_lock, 2),
            ("🛑 Cancel", discord.ButtonStyle.danger, self.on_cancel, 2),
        ):
            button = discord.ui.Button(label=label, style=style, row=row)
            button.callback = callback
            self.add_item(button)

    async def refresh(self):
        """Redraws the lobby message after a change made somewhere else (like a team's own panel)."""
        self.rebuild()
        if self.message:
            try:
                await self.message.edit(embed=self.embed(), view=self)
            except discord.HTTPException:
                pass

    async def _need_manager(self, interaction: discord.Interaction) -> bool:
        if await can_manage_bracket(interaction, self.host_id):
            return True
        await interaction.response.send_message("Only the host or a moderator can do that.", ephemeral=True)
        return False

    # -- creating and opening teams
    async def on_create(self, interaction: discord.Interaction):
        if self.locked:
            await interaction.response.send_message("This bracket is already locked.", ephemeral=True); return
        await interaction.response.send_modal(TeamNameModal("Name your team", self.create_team))

    async def create_team(self, interaction: discord.Interaction, raw_name: str):
        name = " ".join(raw_name.split())[:MAX_TEAM_NAME]
        error = None
        manager = await can_manage_bracket(interaction, self.host_id)
        mine = self.team_of(interaction.user.id)
        if self.locked:
            error = "This bracket is already locked."
        elif not name:
            error = "Give your team a name."
        elif self.name_taken(name):
            error = f"There's already a team called **{name}**."
        elif len(self.teams) >= MAX_BRACKET_TEAMS:
            error = f"The bracket is full ({MAX_BRACKET_TEAMS} teams)."
        elif mine is not None and not manager:
            error = f"You're already in **{mine['name']}** — leave it first."
        if error:
            await interaction.response.send_message(error, ephemeral=True); return
        team = {"name": name, "members": [], "captain": None}
        if mine is None:  # the creator is the captain and first member
            team["members"].append((interaction.user.id, interaction.user.display_name))
            team["captain"] = interaction.user.id
        self.teams.append(team)
        self.rebuild()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def on_team_pick(self, interaction: discord.Interaction, name: str):
        team = self.find_team(name)
        if team is None or self.locked:
            await interaction.response.send_message("That team no longer exists.", ephemeral=True); return
        manager = await can_manage_bracket(interaction, self.host_id) or interaction.user.id == team["captain"]
        panel = TeamPanelView(self, team, manager, interaction.user.id)
        await interaction.response.send_message(embed=panel.embed(), view=panel, ephemeral=True)

    # -- shuffles
    async def on_shuffle_players(self, interaction: discord.Interaction):
        """Mixes everyone between the existing teams; team names and sizes stay."""
        if not await self._need_manager(interaction):
            return
        everyone = [m for t in self.teams for m in t["members"]]
        random.shuffle(everyone)
        for t in self.teams:
            count = len(t["members"])
            t["members"], everyone = everyone[:count], everyone[count:]
            if t["members"] and t["captain"] not in [u for u, _ in t["members"]]:
                t["captain"] = t["members"][0][0]
        self.rebuild()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def on_shuffle_seeding(self, interaction: discord.Interaction):
        if not await self._need_manager(interaction):
            return
        random.shuffle(self.teams)
        self.rebuild()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    # -- lock / cancel
    async def on_lock(self, interaction: discord.Interaction):
        if not await self._need_manager(interaction):
            return
        if self.locked:
            await interaction.response.send_message("Already locked.", ephemeral=True); return
        unfinished = [t["name"] for t in self.teams if len(t["members"]) != self.size]
        error = None
        if unfinished:
            error = f"These teams aren't full ({self.size} players each): {', '.join(unfinished)}"
        elif not 2 <= len(self.teams) <= MAX_BRACKET_TEAMS:
            error = f"A bracket needs 2–{MAX_BRACKET_TEAMS} teams (you have {len(self.teams)})."
        if error:
            await interaction.response.send_message(error, ephemeral=True); return
        self.locked = True  # before any await, so a double click can't start two brackets
        self.stop()
        view = BracketView(Bracket(self.teams), self.host_id, self.size)
        await view.push(interaction)

    async def on_cancel(self, interaction: discord.Interaction):
        if not await self._need_manager(interaction):
            return
        self.locked = True
        self.stop()
        await interaction.response.edit_message(embed=discord.Embed(title="🛑 Bracket cancelled", color=discord.Color.red()), view=None)

    async def on_timeout(self):
        if self.locked or not self.message:
            return
        self.locked = True
        self.rebuild()
        try:
            await self.message.edit(embed=discord.Embed(title="⌛ Bracket setup timed out", color=discord.Color.red()), view=None)
        except discord.HTTPException:
            pass


class TeamPanelView(discord.ui.View):
    """Private panel for one team: add players, rename, remove, join or leave."""

    def __init__(self, lobby: BracketLobbyView, team: dict, manager: bool, viewer_id: int):
        super().__init__(timeout=600)
        self.lobby = lobby
        self.team = team
        self.manager = manager
        self.viewer_id = viewer_id
        self.rebuild()

    def embed(self) -> discord.Embed:
        t, size = self.team, self.lobby.size
        members = "\n".join(
            f"<@{uid}>" + (" 👑" if uid == t["captain"] else "") for uid, _ in t["members"]) or "_empty_"
        embed = discord.Embed(title=f"{t['name']} ({len(t['members'])}/{size})", description=members, color=discord.Color.blurple())
        embed.set_footer(text="Captain, host and moderators can edit. Anyone can join an open spot." if not self.manager
                         else "You can edit this team.")
        return embed

    def open_slots(self) -> int:
        return self.lobby.size - len(self.team["members"])

    def rebuild(self):
        self.clear_items()
        t = self.team
        if self.manager and self.open_slots() > 0:
            add = discord.ui.UserSelect(placeholder="➕ Add players to this team...", min_values=1,
                                        max_values=min(25, self.open_slots()), row=0)
            add.callback = lambda inter: self.on_add(inter, add.values)
            self.add_item(add)
        if self.manager and t["members"]:
            remove = discord.ui.Select(
                placeholder="➖ Remove a player...", row=1,
                options=[discord.SelectOption(label=name[:100], value=str(uid)) for uid, name in t["members"]][:25])
            remove.callback = lambda inter: self.on_remove(inter, int(inter.data["values"][0]))
            self.add_item(remove)
        buttons = []
        if self.manager:
            buttons += [("✏️ Rename", discord.ButtonStyle.gray, self.on_rename), ("🗑 Delete Team", discord.ButtonStyle.danger, self.on_delete)]
        if any(u == self.viewer_id for u, _ in t["members"]):
            buttons.append(("🚪 Leave", discord.ButtonStyle.gray, self.on_leave))
        elif self.open_slots() > 0 and self.lobby.team_of(self.viewer_id) is None:
            buttons.append(("🙋 Join", discord.ButtonStyle.green, self.on_join))
        for label, style, callback in buttons:
            button = discord.ui.Button(label=label, style=style, row=2)
            button.callback = callback
            self.add_item(button)

    async def _alive(self, interaction: discord.Interaction) -> bool:
        if self.lobby.locked or self.team not in self.lobby.teams:
            await interaction.response.send_message("This team or bracket no longer exists.", ephemeral=True)
            return False
        return True

    async def _changed(self, interaction: discord.Interaction):
        self.rebuild()
        await interaction.response.edit_message(embed=self.embed(), view=self)
        await self.lobby.refresh()

    async def on_add(self, interaction: discord.Interaction, users: list):
        if not await self._alive(interaction):
            return
        skipped = []
        for member in users:
            other = self.lobby.team_of(member.id)
            if member.bot:
                skipped.append(f"{member.display_name} is a bot.")
            elif not isinstance(member, discord.Member):
                skipped.append(f"{member.display_name} isn't in this server.")
            elif other is not None:
                skipped.append(f"{member.display_name} is already in {other['name']}.")
            elif self.open_slots() <= 0:
                skipped.append(f"{member.display_name} didn't fit — the team is full.")
            else:
                self.team["members"].append((member.id, member.display_name))
                self.team["captain"] = self.team["captain"] or member.id
        await self._changed(interaction)
        if skipped:
            await interaction.followup.send("\n".join(f"- {s}" for s in skipped), ephemeral=True)

    async def on_remove(self, interaction: discord.Interaction, uid: int):
        if not await self._alive(interaction):
            return
        self._drop(uid)
        await self._changed(interaction)

    def _drop(self, uid: int):
        t = self.team
        t["members"] = [m for m in t["members"] if m[0] != uid]
        if t["captain"] == uid:
            t["captain"] = t["members"][0][0] if t["members"] else None

    async def on_join(self, interaction: discord.Interaction):
        if not await self._alive(interaction):
            return
        if self.open_slots() <= 0 or self.lobby.team_of(interaction.user.id) is not None:
            await interaction.response.send_message("You can't join this team.", ephemeral=True); return
        self.team["members"].append((interaction.user.id, interaction.user.display_name))
        self.team["captain"] = self.team["captain"] or interaction.user.id
        await self._changed(interaction)

    async def on_leave(self, interaction: discord.Interaction):
        if not await self._alive(interaction):
            return
        self._drop(interaction.user.id)
        await self._changed(interaction)

    async def on_rename(self, interaction: discord.Interaction):
        if not await self._alive(interaction):
            return
        await interaction.response.send_modal(TeamNameModal("Rename team", self.rename, self.team["name"]))

    async def rename(self, interaction: discord.Interaction, raw_name: str):
        name = " ".join(raw_name.split())[:MAX_TEAM_NAME]
        if not await self._alive(interaction):
            return
        if not name or self.lobby.name_taken(name, ignore=self.team):
            await interaction.response.send_message("That name is empty or already taken.", ephemeral=True); return
        self.team["name"] = name
        await self._changed(interaction)

    async def on_delete(self, interaction: discord.Interaction):
        if not await self._alive(interaction):
            return
        self.lobby.teams.remove(self.team)
        await interaction.response.edit_message(content="🗑 Team deleted.", embed=None, view=None)
        await self.lobby.refresh()


@bot.tree.command(name="bracket", description="Run a single-elimination tournament with named teams.")
@app_commands.describe(size="Players per team", players="Optional: paste @mentions to auto-make random teams")
@app_commands.choices(size=SIZE_CHOICES)
async def bracket_command(interaction: discord.Interaction, size: app_commands.Choice[int], players: str = None):
    if interaction.guild is None:
        await interaction.response.send_message("Use this in a server.", ephemeral=True); return
    start, teams, leftover = [], [], []
    for uid in parse_player_ids(players or ""):
        member = interaction.guild.get_member(uid)
        if member is not None and not member.bot:
            start.append((member.id, member.display_name))
    if start:
        random.shuffle(start)
        teams = make_teams(start, size.value)[:MAX_BRACKET_TEAMS]
        leftover = [name for _, name in start[len(teams) * size.value:]]
    view = BracketLobbyView(size.value, interaction.user.id, teams)
    await interaction.response.send_message(embed=view.embed(), view=view)
    message = await interaction.original_response()
    try:  # a plain message can be edited after the 15-minute interaction window
        message = await interaction.channel.fetch_message(message.id)
    except (discord.HTTPException, AttributeError):
        pass
    view.message = message
    if leftover:
        await interaction.followup.send(f"Not placed (not enough for a full team): {', '.join(leftover)}", ephemeral=True)


@bot.tree.command(name="copymatch", description="Start a new match with the same players as an earlier one.")
@app_commands.describe(
    lineup_id="The Lineup ID shown under a match",
    rebalance="Reshuffle the teams by current ELO (default: keep the same teams)",
)
async def copymatch(interaction: discord.Interaction, lineup_id: int, rebalance: bool = False):
    guild = interaction.guild
    lineup = get_lineup(lineup_id, guild.id) if guild else None
    if lineup is None:
        await interaction.response.send_message(f"No lineup `{lineup_id}` found in this server.", ephemeral=True); return
    gone = [name for uid, name in lineup[1] + lineup[2] if guild.get_member(uid) is None]
    if gone:
        await interaction.response.send_message(f"Can't copy — no longer in the server: {', '.join(gone)}", ephemeral=True); return
    await interaction.response.send_message(f"🔁 Copying lineup `{lineup_id}`...", ephemeral=True)
    await copy_match(interaction.channel, lineup, interaction.user.id, rebalance)


@bot.tree.command(name="daily", description="Claim your daily credits for betting.")
async def daily(interaction: discord.Interaction):
    uid = interaction.user.id
    paid, next_time = claim_daily(uid, int(datetime.now(timezone.utc).timestamp()))
    if not paid:
        await interaction.response.send_message(f"Already claimed. Come back <t:{next_time}:R>.", ephemeral=True); return
    await interaction.response.send_message(
        f"💰 You claimed **${DAILY_AMOUNT:,}**. Balance: **${get_balance(uid):,}**. Next claim <t:{next_time}:R>."
    )


@bot.tree.command(name="quickmatch", description="Same players, shuffled ELO-balanced teams — no menu needed.")
@app_commands.describe(
    size="Players per team (default: everyone from the lineup)",
    lineup_id="Which group of players (default: the latest match)",
    fully_random="Ignore ELO and split completely at random",
)
@app_commands.choices(size=SIZE_CHOICES)
async def quickmatch(interaction: discord.Interaction, size: app_commands.Choice[int] = None,
                     lineup_id: int = None, fully_random: bool = False):
    guild = interaction.guild
    if guild and lineup_id is None:
        lineup_id = latest_lineup_id(guild.id)
    lineup = get_lineup(lineup_id, guild.id) if guild and lineup_id is not None else None
    if lineup is None:
        await interaction.response.send_message("No earlier match found. Start one with /elomatch first.", ephemeral=True); return
    _, team_a, team_b = lineup
    players = [p for p in team_a + team_b if guild.get_member(p[0]) is not None]
    needed = size.value * 2 if size else len(players)
    if len(players) < max(needed, 2):
        await interaction.response.send_message(
            f"Lineup `{lineup_id}` only has {len(players)} player(s) still here — pick a smaller size or use /elomatch.",
            ephemeral=True,
        ); return

    picked = random.sample(players, needed)  # extra players sit out at random
    team_size = (needed + 1) // 2
    rated = [(uid, name, get_size_rating(uid, name, team_size)["elo"]) for uid, name in picked]
    if fully_random:
        new_a, new_b = rated[:team_size], rated[team_size:]  # `picked` is already in random order
    else:
        previous = {frozenset(uid for uid, _ in team) for team in (team_a, team_b)}
        new_a, new_b = random_balanced_teams(rated, previous)

    sitting = [name for uid, name in players if (uid, name) not in picked]
    note = f" Sitting out: {', '.join(sitting)}. Use lineup_id:{lineup_id} again to include them next time." if sitting else ""
    await interaction.response.send_message(f"🎲 Shuffling lineup `{lineup_id}`.{note}", ephemeral=True)
    await post_match(interaction.channel, CopiedLobby(team_size, interaction.user.id), new_a, new_b)


@bot.tree.command(name="balance", description="Check your betting money or someone else's.")
async def balance(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    await interaction.response.send_message(f"💰 {member.display_name} has **${get_balance(member.id):,}**.")


@bot.tree.command(name="report", description="Report a 1v1 result to update ELO.")
@app_commands.describe(winner="Player who won", loser="Player who lost")
async def report(interaction: discord.Interaction, winner: discord.Member, loser: discord.Member):
    if winner.id == loser.id:
        await interaction.response.send_message("Can't be the same person.", ephemeral=True); return
    (w_before, w_after), (l_before, l_after) = update_elo_1v1(winner.id, winner.display_name, loser.id, loser.display_name)
    changes = [
        {"user_id": winner.id, "username": winner.display_name, "elo_before": w_before, "elo_after": w_after, "result": "win"},
        {"user_id": loser.id, "username": loser.display_name, "elo_before": l_before, "elo_after": l_after, "result": "loss"},
    ]
    size_changes = update_size_elo([(winner.id, winner.display_name)], [(loser.id, loser.display_name)], True, 1)
    match_id = record_match(interaction.user.id, None, winner.display_name, changes, size_changes)
    embed = discord.Embed(title="📊 Match Reported", color=discord.Color.gold())
    embed.add_field(name=f"🏆 {winner.display_name}", value=f"{w_before} → **{w_after}** (+{w_after - w_before})", inline=True)
    embed.add_field(name=f"💀 {loser.display_name}", value=f"{l_before} → **{l_after}** ({l_after - l_before})", inline=True)
    pay_match_rewards(match_id, [winner.id])
    embed.add_field(name="💰 Win bonus", value=f"{winner.display_name} +${WIN_BONUS:,}", inline=False)
    embed.add_field(
        name="1v1 ELO",
        value="\n".join(f"{c['username']}: {c['elo_before']} → **{c['elo_after']}**" for c in size_changes),
        inline=False,
    )
    embed.set_footer(text=f"Match ID {match_id} — /rewindmatch match_id:{match_id} if this needs correcting.")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="forcewin", description="Force a win for a player's team in their open match (host or moderator).")
@app_commands.describe(
    player="Someone on the team that should win",
    loser_score="Points the losing team got (winner gets 3)",
)
async def forcewin(interaction: discord.Interaction, player: discord.Member,
                   loser_score: app_commands.Range[int, 0, 2] = 0):
    view = find_open_match(interaction.guild.id, player.id) if interaction.guild else None
    if view is None:
        await interaction.response.send_message(f"{player.display_name} isn't in an open match.", ephemeral=True); return
    error = view._force_error(interaction)
    if error:
        await interaction.response.send_message(error, ephemeral=True); return
    team_a_won = player.id in [uid for uid, _ in view.team_a_tuples]
    score = (WIN_SCORE, loser_score) if team_a_won else (loser_score, WIN_SCORE)
    embed = view.apply_result(interaction.user.id, team_a_won, score)
    await interaction.response.send_message(embed=embed)
    try:
        await view.message.edit(view=view)  # grey out the buttons on the original match message
    except discord.HTTPException:
        pass


@bot.tree.command(name="setscore", description="Add or correct the score of a past match.")
@app_commands.describe(
    match_id="The match ID shown when the result was reported",
    winner_score="Points the winning team got",
    loser_score="Points the losing team got",
)
async def setscore(interaction: discord.Interaction, match_id: int,
                   winner_score: app_commands.Range[int, 0, 99], loser_score: app_commands.Range[int, 0, 99]):
    info = get_match_info(match_id)
    if info is None:
        await interaction.response.send_message(f"No match found with ID `{match_id}`.", ephemeral=True); return
    reported_by, map_name, winner, undone = info
    is_mod = interaction.guild is not None and interaction.user.guild_permissions.manage_guild
    if not (interaction.user.id == reported_by or is_mod or await bot.is_owner(interaction.user)):
        await interaction.response.send_message(
            "Only the person who reported this match, a moderator or the bot owner can set its score.", ephemeral=True
        ); return
    if undone:
        await interaction.response.send_message(f"Match `{match_id}` was rewound, so it can't be scored.", ephemeral=True); return
    if winner_score <= loser_score:
        await interaction.response.send_message(
            "The winner's score must be higher. If the wrong team was recorded as winner, use /rewindmatch.", ephemeral=True
        ); return
    # Scores are stored as (Team A, Team B). A /report 1v1 stores the winner first.
    team_b_won = winner == "🟥 Team B"
    score = (loser_score, winner_score) if team_b_won else (winner_score, loser_score)
    conn = sqlite3.connect(DB_FILE)
    with conn:
        conn.execute("UPDATE matches SET score_a = ?, score_b = ? WHERE match_id = ?", (*score, match_id))
    conn.close()
    await interaction.response.send_message(
        f"📝 Match `{match_id}` on {map_name or '1v1'}: **{winner}** won **{winner_score}-{loser_score}**."
    )


@bot.tree.command(name="giveelo", description="Give or remove ELO (bot owner or moderator).")
@app_commands.describe(
    member="Whose ELO to change",
    amount="ELO to add — use a negative number to remove",
    size="Match size (leave empty to change overall and every size)",
)
@app_commands.choices(size=SIZE_CHOICES)
async def giveelo(interaction: discord.Interaction, member: discord.Member,
                  amount: app_commands.Range[int, -10000, 10000], size: app_commands.Choice[int] = None):
    is_mod = interaction.guild is not None and interaction.user.guild_permissions.manage_guild
    if not (is_mod or await bot.is_owner(interaction.user)):
        await interaction.response.send_message("Only the bot owner or a moderator (Manage Server) can change ELO.", ephemeral=True); return
    changes = give_elo(member.id, member.display_name, amount, size.value if size else None)
    lines = [f"{label}: {before} → **{after}**" for label, before, after in changes]
    embed = discord.Embed(
        title=f"⚙️ ELO {amount:+} for {member.display_name}", description="\n".join(lines), color=discord.Color.blue()
    )
    embed.set_footer(text=f"Changed by {interaction.user.display_name}")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="rewindmatch", description="Undo a match's ELO changes — for a miscalculated or wrongly reported result.")
@app_commands.describe(match_id="The match ID shown when the result was reported")
async def rewindmatch(interaction: discord.Interaction, match_id: int):
    info = get_match_info(match_id)
    if info is None:
        await interaction.response.send_message(f"No match found with ID `{match_id}`.", ephemeral=True); return
    reported_by, map_name, winner, undone = info
    if undone:
        await interaction.response.send_message(f"Match `{match_id}` was already rewound.", ephemeral=True); return
    is_reporter = reported_by is not None and interaction.user.id == reported_by
    is_mod = interaction.guild is not None and interaction.user.guild_permissions.manage_guild
    if not (is_reporter or is_mod):
        await interaction.response.send_message(
            "Only the person who reported this match or a server moderator (Manage Server) can rewind it.",
            ephemeral=True,
        )
        return
    changes = rewind_match(match_id)
    voided = void_match_bets(match_id)
    reverse_match_rewards(match_id)
    lines = [f"**Match `{match_id}` rewound** — winner was `{winner}` on {map_name or '1v1'}", ""]
    for username, before, after in changes:
        diff = after - before
        lines.append(f"{username}: {before} → **{after}** ({'+' if diff >= 0 else ''}{diff})")
    if voided:
        lines += ["", f"💰 {voided} bet(s) voided and balances restored."]
    embed = discord.Embed(title="⏪ Match Rewound", description="\n".join(lines), color=discord.Color.dark_teal())
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="resetseason", description="Snapshot the leaderboard and reset everyone's ELO to 1000 for a new season.")
@app_commands.describe(
    label="Optional label for the season that's ending (e.g. 'November 2026')",
    confirm="Set true to actually reset — this affects every player on the leaderboard.",
)
async def resetseason(interaction: discord.Interaction, label: str = None, confirm: bool = False):
    if interaction.guild is None or not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message("You need the Manage Server permission to reset the season.", ephemeral=True); return
    if not confirm:
        await interaction.response.send_message(
            f"This saves the current standings, then resets **every player's ELO to {STARTING_ELO}** and clears wins/losses. "
            "Run again with `confirm:true` to proceed.",
            ephemeral=True,
        )
        return
    season_id, rows = snapshot_and_reset_season(label)
    if not rows:
        await interaction.response.send_message(f"Season `{season_id}` closed with no players on the board. Everyone starts at {STARTING_ELO}.")
        return
    lines = []
    for i, (user_id, username, elo_val, wins, losses) in enumerate(rows[:10], start=1):
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
        lines.append(f"{medal} **{username}** — {elo_val} ELO ({wins}W / {losses}L)")
    title = f"🏁 Season {season_id} Ended" + (f" — {label}" if label else "")
    embed = discord.Embed(title=title, description="\n".join(lines), color=discord.Color.dark_purple())
    embed.set_footer(text=f"All {len(rows)} players reset to {STARTING_ELO} ELO, 0W/0L. View later with /season season_id:{season_id}.")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="season", description="View a past season's final standings.")
@app_commands.describe(season_id="The season number to look up", size="Match size (leave empty for overall)")
@app_commands.choices(size=SIZE_CHOICES)
async def season(interaction: discord.Interaction, season_id: int, size: app_commands.Choice[int] = None):
    info, rows = get_season_results(season_id)
    if info is not None and size is not None:
        conn = sqlite3.connect(DB_FILE)
        rows = conn.execute(
            "SELECT username, final_elo, wins, losses, rank FROM season_size_results "
            "WHERE season_id = ? AND size = ? ORDER BY rank LIMIT 10", (season_id, size.value)
        ).fetchall()
        conn.close()
    if info is None:
        await interaction.response.send_message(f"No season `{season_id}` found.", ephemeral=True); return
    ended_at, label = info
    if not rows:
        await interaction.response.send_message(f"Season `{season_id}` has no recorded standings."); return
    lines = []
    for username, final_elo, wins, losses, rank in rows:
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"{rank}.")
        lines.append(f"{medal} **{username}** — {final_elo} ELO ({wins}W / {losses}L)")
    title = f"🏁 Season {season_id} Final Standings" + (f" ({size.name})" if size else "") + (f" — {label}" if label else "")
    embed = discord.Embed(title=title, description="\n".join(lines), color=discord.Color.dark_purple())
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="elo", description="Check your ELO or someone else's.")
@app_commands.describe(size="Match size (leave empty for overall)")
@app_commands.choices(size=SIZE_CHOICES)
async def elo(interaction: discord.Interaction, member: discord.Member = None, size: app_commands.Choice[int] = None):
    member = member or interaction.user
    p = get_or_create_player(member.id, member.display_name)
    if size:
        p = get_size_rating(member.id, member.display_name, size.value)
    wr = round(p["wins"] / (p["wins"] + p["losses"]) * 100) if (p["wins"] + p["losses"]) > 0 else 0
    embed = discord.Embed(title=f"{member.display_name}'s ELO", color=discord.Color.blue())
    embed.add_field(name="ELO", value=str(p["elo"]))
    embed.add_field(name="Wins", value=str(p["wins"]))
    embed.add_field(name="Losses", value=str(p["losses"]))
    embed.add_field(name="Win rate", value=f"{wr}%")
    if size:
        embed.title += f" ({size.name})"
    else:
        by_size = []
        for n in range(1, 7):
            r = get_size_rating(member.id, member.display_name, n)
            by_size.append(f"{n}v{n}: **{r['elo']}** ({r['wins']}W / {r['losses']}L)")
        embed.add_field(name="By match size", value="\n".join(by_size), inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="leaderboard", description="Show the top 10 ELO leaderboard.")
@app_commands.describe(size="Match size (leave empty for overall)")
@app_commands.choices(size=SIZE_CHOICES)
async def leaderboard(interaction: discord.Interaction, size: app_commands.Choice[int] = None):
    rows = get_size_leaderboard(size.value) if size else get_leaderboard(10)
    if not rows:
        await interaction.response.send_message("No players yet — finish a match first."); return
    lines = []
    for i, (username, elo_val, wins, losses) in enumerate(rows, start=1):
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
        lines.append(f"{medal} **{username}** — {elo_val} ELO ({wins}W / {losses}L)")
    embed = discord.Embed(title="🏆 ELO Leaderboard" + (f" — {size.name}" if size else ""), description="\n".join(lines), color=discord.Color.purple())
    await interaction.response.send_message(embed=embed)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN is not set.")
    bot.run(TOKEN)
