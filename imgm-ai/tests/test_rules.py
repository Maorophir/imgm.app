"""
The small rules check_answer() is built from, one table of cases each.

The first test is a contract: the check reads facts (title, hours, platforms,
popularity) back out of the lines search_games writes. If someone changes the line's
format, the check would quietly stop enforcing those rules. This test fails instead.
"""

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from imgm_ai.agent import nodes

from imgm_ai.agent.nodes import (
    fix_game_ids,
    with_web_search,
    game_hours,
    game_platforms,
    is_little_known,
    line_title,
    plays_on,
    same_title,
)
from imgm_ai.agent.schemas import GameCard, Recommendations
from imgm_ai.agent.state import fits_length
from imgm_ai.agent.tools import format_search_result, hours_text, release_text, steam_may_suggest


def test_the_check_reads_what_search_games_writes():
    line = format_search_result(
        {
            "id": 113112,
            "title": "Hades",
            "releaseDate": "2020-09-17",
            "developer": "Supergiant Games",
            "platforms": ["PC", "Nintendo Switch"],
            "genres": ["Roguelike", "Action"],
            "timeToBeat": {"normal": 22.5, "completionist": 95},
            "ratingCount": 3,
            "hypes": 0,
        }
    )
    assert line.startswith("- [id 113112] ")
    assert line_title(line) == "Hades"
    assert game_hours(line) == 22.5
    assert game_platforms(line) == {"PC", "Nintendo Switch"}
    assert is_little_known(line)  # 3 ratings, not hyped


# Release dates: (IGDB's date, the note the line ends with). Far-off dates keep it true every year.
@pytest.mark.parametrize(
    "release, note",
    [
        ("2020-09-17", None),  # out: no note, the model should treat it as released
        ("2099-03-01", "not out yet (due 2099-03-01)"),
        ("2099-12-31", "not out yet (due 2099)"),  # a year-only date, not "31 December"
        (None, None),  # no date at all: no claim either way (and the "(?)" isn't in the title)
    ],
)
def test_search_line_marks_games_not_out_yet(release, note):
    line = format_search_result(
        {
            "id": 52189,
            "title": "Grand Theft Auto VI",
            "releaseDate": release,
            "developer": "Rockstar North",
            "platforms": ["PlayStation 5", "Xbox Series X|S"],
            "genres": ["Adventure"],
            "timeToBeat": {"normal": 50},
            "ratingCount": 40,
            "hypes": 900,
        }
    )
    assert line.endswith(f"· {note}") if note else "not out yet" not in line
    # The note goes at the end, so the check still reads the line as before
    assert line_title(line) == "Grand Theft Auto VI"
    assert game_platforms(line) == {"PlayStation 5", "Xbox Series X|S"}
    assert game_hours(line) == 50


@pytest.mark.parametrize(
    "a, b, same",
    [
        ("Ghost of Yotei", "Ghost of Yōtei", True),  # accents
        ("DOOM: The Dark Ages", "Doom The Dark Ages", True),  # case and punctuation
        ("Hollow Knight", "Hollow Knight: Silksong", False),  # a different game
        ("", "", False),  # no title matches nothing
    ],
)
def test_same_title(a, b, same):
    assert same_title(a, b) is same


@pytest.mark.parametrize(
    "hours, lengths, fits",
    [
        (50, [], True),  # nothing picked: anything goes
        (8, ["short"], True),
        (12, ["short"], False),
        (5, ["short", "long"], True),  # any of the picked lengths
        (20, ["short", "long"], False),
        (10, ["medium"], True),  # the edges count
        (30, ["medium"], True),
    ],
)
def test_fits_length(hours, lengths, fits):
    assert fits_length(hours, lengths) is fits


@pytest.mark.parametrize(
    "platforms, wanted, ok",
    [
        ({"PlayStation 4"}, ["PlayStation 5"], True),  # a PS5 plays PS4 games
        ({"Xbox One"}, ["Xbox Series X|S"], True),
        ({"PlayStation 5"}, ["PlayStation 4"], False),  # not the other way round
        ({"PC"}, ["Nintendo Switch"], False),
        ({"PC", "Nintendo Switch"}, ["PlayStation 5", "Nintendo Switch"], True),
    ],
)
def test_plays_on(platforms, wanted, ok):
    assert plays_on(platforms, wanted) is ok


# The player's Steam menu: (minutes played, the menu, hours to beat, may it be a pick?)
@pytest.mark.parametrize(
    "minutes, steam, hours_to_beat, ok",
    [
        (0, {}, None, True),  # never played: yes
        (0, {"max_library": 0}, None, False),  # nothing from the library at all
        (60, {}, None, False),  # played, and "already played" is off
        (60, {"suggest_played": True}, None, True),  # under the default 2h
        (180, {"suggest_played": True}, None, False),  # over it
        (180, {"suggest_played": True, "played_under": 5}, None, True),
        (3000, {"suggest_played": True, "played_under": None}, None, True),  # no limit: replay
        (90, {"suggest_played": True, "played_under": 5}, 3, False),  # half of a 3h game: finished
        (60, {"suggest_played": True, "played_under": 5}, 3, True),  # a third of it: not yet
        (600, {"suggest_played": True, "played_under": None}, 3, True),  # no limit beats "finished"
    ],
)
def test_steam_may_suggest(minutes, steam, hours_to_beat, ok):
    assert steam_may_suggest({"minutes": minutes}, steam, hours_to_beat) is ok


@pytest.mark.parametrize("minutes, text", [(20, "20 min"), (90, "1.5h"), (600, "10h"), (3600, "60h")])
def test_hours_text(minutes, text):
    assert hours_text(minutes) == text


def lookup(*names: str) -> AIMessage:
    """A model reply that calls these tools."""
    return AIMessage(content="", tool_calls=[{"name": n, "args": {}, "id": f"call-{n}"} for n in names])


QUESTION = HumanMessage(content="co-op games for PS5")


@pytest.mark.parametrize(
    "earlier, reply, web_searches",
    [
        ([], lookup("get_my_taste", "get_my_steam_games"), 1),  # first round, no web: one is added
        ([], lookup("get_my_taste", "search_web"), 1),  # the model searched: left alone
        ([lookup("get_my_taste")], lookup("search_games"), 0),  # a later round: left alone
        ([], AIMessage(content="Hi!"), 0),  # no lookups at all: left alone
    ],
)
def test_every_answer_starts_with_a_web_search(earlier, reply, web_searches):
    calls = with_web_search(reply, [QUESTION, *earlier]).tool_calls
    assert [c["name"] for c in calls].count("search_web") == web_searches
    added = [c for c in calls if c["id"].startswith("web-")]
    if added:  # the backup query: the player's own words and the year
        assert added[0]["args"]["query"].startswith("co-op games for PS5 best games 20")


def test_fix_game_ids_repairs_an_id_the_title_settles():
    verified = {
        1: "- [id 1] Horizon Forbidden West (2022) · …",
        2: "- [id 2] Horizon Forbidden West: Burning Shores (2023) · …",
    }
    answer = Recommendations(
        intro="",
        games=[GameCard(game_id=2, title="Horizon Forbidden West", why="", best_pick=True)],
    )
    assert fix_game_ids(answer, verified).games[0].game_id == 1


def test_fix_game_ids_leaves_a_title_it_cant_settle():
    verified = {2: "- [id 2] Horizon Forbidden West: Burning Shores (2023) · …"}
    answer = Recommendations(
        intro="",
        games=[GameCard(game_id=2, title="Horizon Forbidden West", why="", best_pick=True)],
    )
    # No exact match: the id stays, and the check sends it back instead
    assert fix_game_ids(answer, verified).games[0].game_id == 2


# The chat's release lookup: code compares the dates, the model only repeats the verdict
@pytest.mark.parametrize(
    "release, verdict",
    [
        ("2020-09-17", "out since 2020-09-17"),
        ("2099-03-01", "not out yet (due 2099-03-01)"),
        ("2099-12-31", "not out yet (due 2099)"),  # a year-only date, not "31 December"
        (None, "no release date in the catalog"),
    ],
)
def test_release_text(release, verdict):
    line = release_text({"title": "Grand Theft Auto VI", "developer": "Rockstar North", "releaseDate": release})
    assert line == f"- Grand Theft Auto VI (Rockstar North): {verdict}"


class RecordingModel:
    """A stand-in model: remembers what it was sent, answers with fixed words."""

    def __init__(self):
        self.sent = []

    def invoke(self, messages):
        self.sent = messages
        return AIMessage(content="It's out: it came out on 19 November 2026.")


def a_lookup_round(question="is gta 6 out yet?"):
    """A question, the model's lookup, and the lookup's result."""
    call = {"name": "get_release_date", "args": {"title": "GTA VI"}, "id": "c1", "type": "tool_call"}
    return [
        HumanMessage(content=question),
        AIMessage(content="", tool_calls=[call]),
        ToolMessage(content="- Grand Theft Auto VI (Rockstar North): out since 2026-11-19", name="get_release_date", tool_call_id="c1"),
    ]


# Vertex's Gemini ignores tool_choice="none" once it sees tool calls, so the writer must see none
def test_writing_without_tools_shows_no_tool_calls(monkeypatch):
    plain = RecordingModel()
    monkeypatch.setattr(nodes, "plain_model", plain)
    reply = nodes.write_without_tools("You are Play Next.", a_lookup_round())
    assert reply.text.startswith("It's out")
    assert not any(isinstance(m, ToolMessage) or getattr(m, "tool_calls", None) for m in plain.sent)
    system, *rest = plain.sent
    assert isinstance(system, SystemMessage) and "out since 2026-11-19" in system.content  # the result, as text
    assert [m.content for m in rest] == ["is gta 6 out yet?"]


def test_an_answer_past_its_time_is_written_without_tools(monkeypatch):
    plain = RecordingModel()
    monkeypatch.setattr(nodes, "plain_model", plain)
    monkeypatch.setattr(nodes, "model", None)  # the model with tools must not be called
    state = {"messages": a_lookup_round("something cozy"), "started_at": 1.0}  # long past ANSWER_DEADLINE
    reply = nodes.call_model(state)["messages"][0]
    assert reply.text.startswith("It's out") and not reply.tool_calls
    assert "<budget>" in plain.sent[0].content


def test_an_empty_answer_gets_one_more_try(monkeypatch):
    answers = iter([AIMessage(content=""), AIMessage(content="Resident Evil Requiem.")])
    monkeypatch.setattr(nodes, "plain_model", type("Fake", (), {"invoke": lambda self, m: next(answers)})())
    assert nodes.write_without_tools("You are Play Next.", a_lookup_round()).text == "Resident Evil Requiem."
