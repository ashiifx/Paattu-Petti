"""Unit tests for Antakshari (text mode) — fake bot, fake Saavn validator.

Run:  python -m unittest discover -s tests -v
"""

import asyncio
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import antakshari as ak                       # noqa: E402
from antakshari import AntakshariManager      # noqa: E402
from storage import Storage                   # noqa: E402
from utils import (normalize_title, title_first_letter,  # noqa: E402
                   title_last_letter)

CHAT = -1001

SONGS = {
    "malare": "Malare",
    "ennodu": "Ennodu",
    "onnam": "Onnam",
}


async def fake_validator(typed, letter):
    return SONGS.get(normalize_title(typed))


class FakeBot:
    def __init__(self):
        self.sent = []
        self._next_id = 100

    async def send_message(self, chat_id, text, reply_markup=None):
        self._next_id += 1
        self.sent.append(text)
        return SimpleNamespace(id=self._next_id)

    async def edit_message_text(self, chat_id, msg_id, text,
                                reply_markup=None):
        self.sent.append(text)


def user(uid, name):
    return SimpleNamespace(id=uid, first_name=name)


class TestChainLetters(unittest.TestCase):
    def test_first_last(self):
        self.assertEqual(title_first_letter("Malare"), "m")
        self.assertEqual(title_last_letter("Malare"), "e")
        self.assertEqual(title_first_letter("Kesariya (Official Video)"), "k")
        self.assertEqual(title_last_letter("Kesariya (Official Video)"), "a")
        self.assertEqual(title_first_letter("Tum Hi Ho"), "t")
        self.assertEqual(title_last_letter("Tum Hi Ho"), "o")

    def test_edge(self):
        self.assertEqual(title_first_letter(""), "")
        self.assertEqual(title_last_letter(""), "")
        self.assertEqual(title_first_letter("99 Luftballons"), "l")
        self.assertEqual(title_last_letter("99 Luftballons"), "s")


class TestAkshariStorage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.store = Storage(self.tmp.name)

    def tearDown(self):
        self.store.close()
        os.unlink(self.tmp.name)

    def test_points_and_board(self):
        self.assertEqual(self.store.add_akshari_points(CHAT, 1, "Ashif", 1), 1)
        self.assertEqual(self.store.add_akshari_points(CHAT, 1, "Ashif", 5), 6)
        self.assertEqual(self.store.add_akshari_points(CHAT, 2, "Bala", 3), 3)
        self.assertEqual(self.store.akshari_leaderboard(CHAT),
                         [("Ashif", 6), ("Bala", 3)])
        self.assertEqual(self.store.akshari_leaderboard(-999), [])


class TestManagerFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.store = Storage(self.tmp.name)
        self.bot = FakeBot()
        self.mgr = AntakshariManager(self.bot, self.store,
                                     validator=fake_validator)
        self.host = user(1, "Host")
        self.other = user(2, "Other")

    async def asyncTearDown(self):
        await self.mgr.cancel(CHAT)
        self.store.close()
        os.unlink(self.tmp.name)

    async def _started_game(self):
        self.assertEqual(await self.mgr.open_lobby(CHAT, self.host), "opened")
        self.assertEqual(await self.mgr.open_lobby(CHAT, self.host), "already")
        self.assertEqual(await self.mgr.join(CHAT, self.other), "joined")
        self.assertEqual(await self.mgr.join(CHAT, self.other), "already")
        self.assertEqual(await self.mgr.start_game(CHAT, self.other.id),
                         "nothost")
        self.assertEqual(await self.mgr.start_game(CHAT, self.host.id),
                         "started")
        game = self.mgr.games[CHAT]
        game["letter"] = "m"   # deterministic chain start
        return game

    def _current_user(self, game):
        uid = game["order"][game["turn_idx"]]
        return self.host if uid == self.host.id else self.other

    async def test_chain_and_scoring(self):
        game = await self._started_game()
        cur = self._current_user(game)
        nxt = self.other if cur is self.host else self.host

        # Not your turn -> ignored completely.
        self.assertFalse(await self.mgr.check_message(CHAT, nxt, "Malare"))
        # Wrong letter -> consumed, gentle warning, no score, same turn.
        self.assertTrue(await self.mgr.check_message(CHAT, cur, "Kesariya"))
        self.assertEqual(game["players"][cur.id]["score"], 0)
        self.assertIs(self._current_user(game), cur)
        # Unknown song with the right letter -> no penalty, same turn.
        self.assertTrue(await self.mgr.check_message(CHAT, cur, "Mxyzptlk"))
        self.assertIs(self._current_user(game), cur)
        # Correct song -> +1, chain letter = last letter of "Malare" = e,
        # turn passes to the other player.
        self.assertTrue(await self.mgr.check_message(CHAT, cur, "malare"))
        self.assertEqual(game["players"][cur.id]["score"], 1)
        self.assertEqual(game["letter"], "e")
        self.assertIs(self._current_user(game), nxt)
        # Repeat of a used song is rejected even with the letter forced.
        game["letter"] = "m"
        self.assertTrue(await self.mgr.check_message(CHAT, nxt, "Malare"))
        self.assertEqual(game["players"][nxt.id]["score"], 0)
        self.assertIs(self._current_user(game), nxt)
        # The chain continues from the new player's correct answer.
        game["letter"] = "e"
        self.assertTrue(await self.mgr.check_message(CHAT, nxt, "Ennodu"))
        self.assertEqual(game["players"][nxt.id]["score"], 1)
        self.assertEqual(game["letter"], "u")

    async def test_pass_elimination_and_winner_bonus(self):
        game = await self._started_game()
        # Passing when it's not your turn does nothing.
        cur = self._current_user(game)
        nxt = self.other if cur is self.host else self.host
        self.assertFalse(await self.mgr.pass_turn(CHAT, nxt))
        # Alternate passes: each player loses a life per own pass.
        for _ in range(2):
            cur = self._current_user(game)
            self.assertTrue(await self.mgr.pass_turn(CHAT, cur))
            if CHAT not in self.mgr.games:
                break
            cur = self._current_user(game)
            self.assertTrue(await self.mgr.pass_turn(CHAT, cur))
        # Second pass by the same player eliminated them -> game over.
        self.assertNotIn(CHAT, self.mgr.games)
        board = dict(self.store.akshari_leaderboard(CHAT))
        winner = nxt if game["players"][nxt.id]["alive"] else cur
        self.assertEqual(board[winner.first_name], ak.WINNER_BONUS)
        self.assertTrue(any("wins Antakshari" in s for s in self.bot.sent))

    async def test_timeout_costs_a_life(self):
        old = ak.TURN_SECONDS
        ak.TURN_SECONDS = 0.05
        try:
            game = await self._started_game()
            cur = self._current_user(game)
            await asyncio.sleep(0.08)   # just past ONE turn deadline
            self.assertEqual(game["players"][cur.id]["lives"],
                             ak.START_LIVES - 1)
            self.assertIsNot(self._current_user(game), cur)
        finally:
            ak.TURN_SECONDS = old


if __name__ == "__main__":
    unittest.main()
