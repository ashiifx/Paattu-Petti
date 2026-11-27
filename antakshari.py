"""Antakshari — text-only chain game (Phase 1).

/antakshari opens a lobby, players tap Join, the host starts. On your
turn you type a song title that starts with the last letter of the
previous song; the bot checks it against JioSaavn — fast (~1s) and its
catalog is strongest exactly where this group listens: Indian film
music. Correct = +1 point and the chain moves on instantly. Wrong
letter / repeat / unknown song costs nothing but time — try again
while your 30 seconds last. Timeout or /pass costs a life (2 lives
each); the last player standing gets a +5 winner bonus.

Phase 2 comes later, by Ashif's call: VC singing turns (worth more
points) and bot/human voice play. It is deliberately NOT in here —
streaming a song every turn would stall a game that has to move fast.
Nothing is streamed during an Antakshari game; the bot only referees.
"""

import asyncio
import logging
import random

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import saavn
from utils import (normalize_title, title_first_letter, title_last_letter,
                   titles_match)

log = logging.getLogger("paattu.antakshari")

TURN_SECONDS = 30
START_LIVES = 2
MIN_PLAYERS = 2
MAX_PLAYERS = 12
POINTS_PER_SONG = 1
WINNER_BONUS = 5

# Letters Indian song titles actually start with — no X/Z/Q traps.
START_LETTERS = "ABCDEFGHIKLMNOPRSTUVY"


async def _validate_saavn(typed: str, letter: str):
    """The official title for `typed` if it is a real song whose title
    starts with `letter`, else None. The blocking Saavn search runs in
    an executor, like everywhere else in this bot."""
    loop = asyncio.get_running_loop()
    try:
        tracks = await loop.run_in_executor(
            None, saavn.search_tracks, typed, 5)
    except Exception:
        log.debug("antakshari saavn search failed", exc_info=True)
        return None
    for track in tracks:
        if title_first_letter(track.title) == letter and \
                titles_match(typed, track.title):
            return track.title
    return None


def _mention(player) -> str:
    return f"[{player['name']}](tg://user?id={player['id']})"


class AntakshariManager:
    """One game per chat. A game dict holds the lobby roster, then the
    turn state: order (join order, shuffled at start), lives, in-game
    scores, the set of used songs and the letter to chain from."""

    def __init__(self, bot, store, validator=None):
        self.bot = bot
        self.store = store
        self.validator = validator or _validate_saavn
        self.games = {}   # chat_id -> game dict

    # ------------------------------------------------------------ queries

    def active(self, chat_id: int) -> bool:
        return chat_id in self.games

    def host_id(self, chat_id: int):
        game = self.games.get(chat_id)
        return game["host_id"] if game else None

    # ------------------------------------------------------------ lobby

    def _join(self, game, user):
        game["players"][user.id] = {
            "id": user.id,
            "name": user.first_name or "Someone",
            "lives": START_LIVES,
            "score": 0,
            "alive": True,
        }
        game["order"].append(user.id)

    def _lobby_text(self, game) -> str:
        names = "\n".join(
            f"{i}. {game['players'][uid]['name']}"
            for i, uid in enumerate(game["order"], 1))
        return (f"🎤 **Antakshari — lobby open!**\n\n{names}\n\n"
                f"Tap **Join**, host taps **Start** "
                f"({MIN_PLAYERS}–{MAX_PLAYERS} players).\n"
                f"Type a song starting with the last letter of the "
                f"previous one — {TURN_SECONDS}s per turn, "
                f"{START_LIVES} lives, +{POINTS_PER_SONG} per song, "
                f"winner +{WINNER_BONUS} 🏆")

    @staticmethod
    def _lobby_markup():
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("🎤 Join", callback_data="akshari:join"),
            InlineKeyboardButton("▶️ Start", callback_data="akshari:start"),
        ]])

    async def _refresh_lobby(self, chat_id, game):
        if not game.get("lobby_msg_id"):
            return
        try:
            await self.bot.edit_message_text(
                chat_id, game["lobby_msg_id"], self._lobby_text(game),
                reply_markup=self._lobby_markup())
        except Exception:
            log.debug("antakshari lobby edit failed", exc_info=True)

    async def open_lobby(self, chat_id: int, host) -> str:
        if chat_id in self.games:
            return "already"
        game = {
            "phase": "lobby",
            "host_id": host.id,
            "players": {},
            "order": [],
            "used": set(),
            "letter": None,
            "turn_idx": 0,
            "turn_id": 0,
            "timer": None,
            "checking": False,
            "lobby_msg_id": None,
        }
        self.games[chat_id] = game
        self._join(game, host)
        msg = await self.bot.send_message(
            chat_id, self._lobby_text(game),
            reply_markup=self._lobby_markup())
        game["lobby_msg_id"] = msg.id
        return "opened"

    async def join(self, chat_id: int, user) -> str:
        game = self.games.get(chat_id)
        if not game or game["phase"] != "lobby":
            return "nogame"
        if user.id in game["players"]:
            return "already"
        if len(game["players"]) >= MAX_PLAYERS:
            return "full"
        self._join(game, user)
        await self._refresh_lobby(chat_id, game)
        return "joined"

    # ------------------------------------------------------------ turns

    async def start_game(self, chat_id: int, user_id: int) -> str:
        game = self.games.get(chat_id)
        if not game or game["phase"] != "lobby":
            return "nogame"
        if user_id != game["host_id"]:
            return "nothost"
        if len(game["players"]) < MIN_PLAYERS:
            return "few"
        game["phase"] = "playing"
        random.shuffle(game["order"])
        game["turn_idx"] = 0
        game["letter"] = random.choice(START_LETTERS).lower()
        await self._begin_turn(
            chat_id, game,
            prefix="🎶 **Antakshari thudangi!** Chain adikku 🎤")
        return "started"

    def _current(self, game):
        return game["players"][game["order"][game["turn_idx"]]]

    def _arm_timer(self, chat_id, game):
        old = game.get("timer")
        if old and not old.done():
            old.cancel()
        game["timer"] = asyncio.create_task(
            self._turn_timer(chat_id, game["turn_id"]))

    async def _begin_turn(self, chat_id, game, prefix=None):
        game["turn_id"] += 1
        game["checking"] = False
        player = self._current(game)
        lives = "❤️" * player["lives"]
        turn = (f"🎵 {_mention(player)} — your turn! Song starting "
                f"with **{game['letter'].upper()}** ⏱ {TURN_SECONDS}s "
                f"{lives}\nType the title in chat — /pass if blank.")
        text = f"{prefix}\n\n{turn}" if prefix else turn
        await self.bot.send_message(chat_id, text)
        self._arm_timer(chat_id, game)

    async def _turn_timer(self, chat_id, turn_id):
        try:
            await asyncio.sleep(TURN_SECONDS)
        except asyncio.CancelledError:
            return
        game = self.games.get(chat_id)
        if not game or game["phase"] != "playing" \
                or game["turn_id"] != turn_id:
            return
        await self._fail_turn(chat_id, game, "⏰ Time up")

    def _next_alive_idx(self, game, start):
        idx = start
        for _ in range(len(game["order"])):
            idx = (idx + 1) % len(game["order"])
            if game["players"][game["order"][idx]]["alive"]:
                return idx
        return start

    async def _fail_turn(self, chat_id, game, why: str):
        """Timeout or /pass: the current player loses a life and the
        SAME letter passes to the next player still alive."""
        player = self._current(game)
        player["lives"] -= 1
        note = f"{why} — {_mention(player)}"
        if player["lives"] <= 0:
            player["alive"] = False
            note += " — 💔 out of lives, **eliminated!**"
        else:
            note += f" — 💔 {player['lives']} life left."
        alive = [p for p in game["players"].values() if p["alive"]]
        if len(alive) <= 1:
            await self._finish(chat_id, game, note)
            return
        game["turn_idx"] = self._next_alive_idx(game, game["turn_idx"])
        await self._begin_turn(chat_id, game, prefix=note)

    async def pass_turn(self, chat_id: int, user) -> bool:
        game = self.games.get(chat_id)
        if not game or game["phase"] != "playing" or user is None:
            return False
        if self._current(game)["id"] != user.id:
            return False
        timer = game.get("timer")
        if timer and not timer.done():
            timer.cancel()
        await self._fail_turn(chat_id, game, "⏭ Passed")
        return True

    # ------------------------------------------------------------ answers

    async def check_message(self, chat_id: int, user, text: str) -> bool:
        """Feed a plain chat message. Only the current player's messages
        count as answers; anything else is normal chat. Returns True if
        the message was consumed as an answer attempt."""
        game = self.games.get(chat_id)
        if not game or game["phase"] != "playing" or not text:
            return False
        if user is None or self._current(game)["id"] != user.id:
            return False
        typed = text.strip()
        if not typed or typed.startswith("/"):
            return False
        if game["checking"]:
            return True   # a check is already running — swallow repeats
        letter = game["letter"]
        if title_first_letter(typed) != letter:
            await self.bot.send_message(
                chat_id,
                f"❌ **{letter.upper()}** il thudanguna song venam — "
                "try again, clock is running! ⏱")
            return True
        if normalize_title(typed) in game["used"]:
            await self.bot.send_message(
                chat_id, "♻️ Aa song already used — vere parayu!")
            return True
        game["checking"] = True
        turn_id = game["turn_id"]
        try:
            official = await self.validator(typed, letter)
        finally:
            game["checking"] = False
        # The turn may have timed out / been passed while Saavn answered.
        if self.games.get(chat_id) is not game \
                or game["phase"] != "playing" \
                or game["turn_id"] != turn_id:
            return True
        player = self._current(game)
        if official is None:
            await self.bot.send_message(
                chat_id,
                f"🤔 **{typed}** enna song kandilla — vere try cheyyu!")
            return True
        norm = normalize_title(official)
        if norm in game["used"]:
            await self.bot.send_message(
                chat_id, "♻️ Aa song already used — vere parayu!")
            return True
        game["used"].add(norm)
        game["used"].add(normalize_title(typed))
        player["score"] += POINTS_PER_SONG
        self.store.add_akshari_points(
            chat_id, player["id"], player["name"], POINTS_PER_SONG)
        game["letter"] = title_last_letter(official) or letter
        game["turn_idx"] = self._next_alive_idx(game, game["turn_idx"])
        await self._begin_turn(
            chat_id, game,
            prefix=f"✅ **{official}** — {player['name']} "
                   f"+{POINTS_PER_SONG}!")
        return True

    # ------------------------------------------------------------ ending

    async def _finish(self, chat_id, game, note=None):
        timer = game.get("timer")
        if timer and not timer.done():
            timer.cancel()
        self.games.pop(chat_id, None)
        alive = [p for p in game["players"].values() if p["alive"]]
        standings = sorted(game["players"].values(),
                           key=lambda p: p["score"], reverse=True)
        lines = []
        if note:
            lines.append(note)
        if alive:
            winner = alive[0]
            total = self.store.add_akshari_points(
                chat_id, winner["id"], winner["name"], WINNER_BONUS)
            lines.append(
                f"🏆 **{winner['name']}** wins Antakshari! "
                f"(+{WINNER_BONUS} bonus, total: {total})")
        else:
            lines.append("🏁 Game over — no winner this time!")
        lines.append("\n**Final scores**")
        lines += [f"{i}. {p['name']} — {p['score']} songs"
                  for i, p in enumerate(standings, 1)]
        await self.bot.send_message(chat_id, "\n".join(lines))

    async def cancel(self, chat_id: int, announce: bool = False) -> bool:
        game = self.games.pop(chat_id, None)
        if not game:
            return False
        timer = game.get("timer")
        if timer and not timer.done():
            timer.cancel()
        if announce:
            await self.bot.send_message(
                chat_id, "⏹ Antakshari stopped. /antakshari to play again 🎤")
        return True
