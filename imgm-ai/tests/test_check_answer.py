"""
check_answer() is where Play Next's hard rules live: the prompt asks, the code enforces.

Each test hands the check a finished answer written by hand, with the search results
it was based on, and looks at what comes back. No model, no database: the two
database reads are swapped for plain lists (monkeypatch), so every run is the same.
"""

import time

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph import END

from imgm_ai.agent import nodes
from imgm_ai.agent.schemas import BriefGroup, GameCard, Mention, Recommendations
from imgm_ai.agent.state import CHECK_FEEDBACK
from imgm_ai.agent.tools import FAMILY_SECTIONS, format_search_result


def game(id, title, hours=20, platforms=("PC", "PlayStation 5"), ratings=500):
    """A catalog game as Express sends it (what format_search_result reads)."""
    return {
        "id": id,
        "title": title,
        "releaseDate": "2020-01-01",
        "developer": "Some Studio",
        "platforms": list(platforms),
        "genres": ["Adventure"],
        "timeToBeat": {"normal": hours} if hours else None,
        "ratingCount": ratings,
        "hypes": 0,
    }


# What search_games "found" in every test conversation
CATALOG = [
    game(1, "Hades", hours=20),
    game(2, "Celeste", hours=8),
    game(3, "Hollow Knight", hours=27),
    game(4, "Dead Cells", hours=15),
    game(5, "Slay the Spire", hours=12),
    game(6, "Tunic", hours=14),
    game(7, "Tiny Fan Game", ratings=2),
    game(8, "Bloodborne", platforms=("PlayStation 4",)),
]


def search_result(games) -> ToolMessage:
    """search_games' answer, in the tool's own format."""
    text = "\n".join(format_search_result(g) for g in games)
    return ToolMessage(content=text, name="search_games", tool_call_id="search")


def family_result(of, of_id, series=(), studio=()) -> ToolMessage:
    """get_game_family's answer, with the tool's own headings."""
    lines = [f"The family of {of} [id {of_id}]"]
    lines += [FAMILY_SECTIONS["series"], *(format_search_result(g) for g in series)]
    lines += [FAMILY_SECTIONS["studio"], *(format_search_result(g) for g in studio)]
    return ToolMessage(content="\n".join(lines), name="get_game_family", tool_call_id="family")


def card(id, title=None, best=False, fit="strong") -> GameCard:
    title = title or next(g["title"] for g in CATALOG if g["id"] == id)
    return GameCard(game_id=id, title=title, why="Because.", best_pick=best, fit=fit)


def answer(*cards, **fields) -> Recommendations:
    return Recommendations(intro="Here you go.", games=list(cards), **fields)


def good_answer(**fields) -> Recommendations:
    """Five verified games, one Best Pick: breaks no rule."""
    return answer(card(1, best=True), card(2), card(3), card(4), card(5), **fields)


@pytest.fixture
def check(monkeypatch):
    """Runs check_answer on an answer; keyword arguments set up the conversation."""

    def run(
        recommendations,
        *,
        messages=(),
        preferences=None,
        rejected=(),
        reviewed=(),
        steam=None,
        library=(),
        fix_attempts=0,
        started_at=None,
    ):
        # The check's two database reads: the games the player reviewed, their Steam library
        monkeypatch.setattr(nodes, "load_player_game_ids", lambda user_id: list(reviewed))
        monkeypatch.setattr(nodes, "load_steam_games", lambda user_id: list(library))
        state = {
            "messages": [HumanMessage("games like Hades"), search_result(CATALOG), *messages],
            "recommendations": recommendations,
            "preferences": preferences or {},
            "rejected": [{"game_id": i, "title": "?"} for i in rejected],
            "fix_attempts": fix_attempts,
            "started_at": started_at or time.time(),
        }
        config = {"configurable": {"user_id": "player-1", "steam": steam or {}}}
        return nodes.check_answer(state, config)

    return run


def only_problem(result) -> str:
    assert len(result["check_problems"]) == 1, result["check_problems"]
    return result["check_problems"][0]


# The answer passes


def test_a_good_answer_passes(check):
    result = check(good_answer())
    assert result["check_problems"] == []
    assert "messages" not in result  # nothing sent back to the agent


# The rules the prompt asks for, enforced


def test_exactly_five_games(check):
    result = check(answer(card(1, best=True), card(2), card(3), card(4)))
    assert "exactly 5 games (you gave 4)" in only_problem(result)


def test_each_game_once(check):
    result = check(answer(card(1, best=True), card(2), card(3), card(4), card(4)))
    assert "only once" in only_problem(result)


def test_a_game_no_search_found_is_refused(check):
    made_up = GameCard(game_id=999, title="Hades 3", why="", best_pick=False)
    result = check(answer(card(1, best=True), card(2), card(3), card(4), made_up))
    assert "Hades 3 was not verified" in only_problem(result)


def test_an_id_that_belongs_to_another_game(check):
    # The formatter copied a neighbour's id: "Silksong" with Hollow Knight's id
    mixed_up = card(3, title="Hollow Knight: Silksong")
    result = check(answer(card(1, best=True), card(2), mixed_up, card(4), card(5)))
    assert "belongs to Hollow Knight" in only_problem(result)


def test_never_a_game_the_player_reviewed(check):
    result = check(good_answer(), reviewed=[2])
    assert "already reviewed Celeste" in only_problem(result)


def test_never_a_game_the_player_turned_down(check):
    result = check(good_answer(), rejected=[4])
    assert "doesn't want Dead Cells" in only_problem(result)


def test_exactly_one_best_pick(check):
    none = check(answer(card(1), card(2), card(3), card(4), card(5)))
    two = check(answer(card(1, best=True), card(2, best=True), card(3), card(4), card(5)))
    assert "exactly one game as the Best Pick" in only_problem(none)
    assert "exactly one game as the Best Pick" in only_problem(two)


def test_practically_unknown_games_are_refused(check):
    result = check(answer(card(1, best=True), card(2), card(3), card(4), card(7)))
    assert "Tiny Fan Game is practically unknown" in only_problem(result)


# Platforms


def test_a_game_not_on_the_players_platforms(check):
    result = check(
        answer(card(1, best=True), card(2), card(3), card(4), card(8)),
        preferences={"platforms": ["PC"]},
    )
    assert "Bloodborne isn't playable" in only_problem(result)


def test_ps4_games_count_for_a_ps5(check):
    result = check(
        answer(card(1, best=True), card(2), card(3), card(4), card(8)),
        preferences={"platforms": ["PlayStation 5"]},
    )
    assert result["check_problems"] == []


# Length


def test_the_players_length_answer(check):
    # "medium" is 10-30h: Celeste (8h) is too short
    result = check(good_answer(), preferences={"game_length": ["medium"]})
    assert "Celeste takes about 8h to beat" in only_problem(result)


def test_a_length_from_the_players_words(check):
    # "shorter ones, under 25 hours": Hollow Knight (27h) is too long
    result = check(good_answer(max_hours=25))
    assert "under 25h" in only_problem(result)


def test_a_length_answer_the_player_set_aside(check):
    result = check(good_answer(length_set_aside=True), preferences={"game_length": ["short"]})
    assert result["check_problems"] == []


# The formatter's own grade


def test_a_weak_fit_goes_back_once(check):
    weak = card(5, fit="weak")
    first = check(answer(card(1, best=True), card(2), card(3), card(4), weak))
    second = check(answer(card(1, best=True), card(2), card(3), card(4), weak), fix_attempts=1)
    assert "weak fit" in only_problem(first)
    assert second["check_problems"] == []  # judged once: it can't cost a second round


# A game the player named, and its family

WITCHER_SERIES = [game(31, "The Witcher 2"), game(32, "The Witcher")]
CDPR_GAMES = [game(33, "Cyberpunk 2077"), game(34, "Thronebreaker"), game(35, "Gwent")]
WITCHER_FAMILY = family_result("The Witcher 3", 30, series=WITCHER_SERIES, studio=CDPR_GAMES)


def test_never_the_game_the_player_named(check):
    named = GameCard(game_id=30, title="The Witcher 3", why="", best_pick=False)
    witcher_3 = search_result([game(30, "The Witcher 3")])
    result = check(
        answer(card(1, best=True), card(2), card(3), card(4), named),
        messages=[WITCHER_FAMILY, witcher_3],
    )
    assert "the game the player named" in only_problem(result)


def witcher_card(id):
    title = next(g["title"] for g in WITCHER_SERIES + CDPR_GAMES if g["id"] == id)
    return GameCard(game_id=id, title=title, why="", best_pick=False)


def test_one_game_from_the_series(check):
    result = check(
        answer(card(1, best=True), card(2), card(3), witcher_card(31), witcher_card(32)),
        messages=[WITCHER_FAMILY],
    )
    assert "are all from The Witcher 3's series" in only_problem(result)


def test_three_games_from_the_family(check):
    result = check(
        answer(card(1, best=True), witcher_card(31), witcher_card(33), witcher_card(34), witcher_card(35)),
        messages=[WITCHER_FAMILY],
    )
    assert "keep at most 3" in only_problem(result)


def test_more_of_the_series_when_the_player_asked_for_it(check):
    result = check(
        answer(card(1, best=True), card(2), card(3), witcher_card(31), witcher_card(32), asked_for_series=True),
        messages=[WITCHER_FAMILY],
    )
    assert result["check_problems"] == []


# The player's Steam menu (the same steam_may_suggest the tool uses)


def owned(id, minutes):
    return {"game_id": id, "title": "?", "minutes": minutes, "minutes_recent": 0, "shared": False}


def test_a_played_steam_game_is_refused_by_default(check):
    result = check(good_answer(), steam={"use": True}, library=[owned(1, 600)])
    assert "played Hades for 10h on Steam" in only_problem(result)


def test_a_steam_game_never_played_is_fine(check):
    result = check(good_answer(), steam={"use": True}, library=[owned(1, 0)])
    assert result["check_problems"] == []


def test_at_most_max_library_picks_from_steam(check):
    result = check(
        good_answer(),
        steam={"use": True, "max_library": 1},
        library=[owned(1, 0), owned(2, 0)],
    )
    assert "at most 1 of those" in only_problem(result)


def test_steam_switched_off_is_ignored(check):
    result = check(good_answer(), steam={"use": False}, library=[owned(1, 600)])
    assert result["check_problems"] == []


# Honorable mentions: dropped quietly, never sent back


def test_mentions_that_break_a_rule_are_dropped(check):
    mentions = [
        Mention(game_id=6, title="Tunic", label="Small and sharp", why="."),  # fine
        Mention(game_id=7, title="Tiny Fan Game", label="Unknown", why="."),  # practically unknown
        Mention(game_id=1, title="Hades", label="Again", why="."),  # already a card
        Mention(game_id=999, title="Made Up", label="?", why="."),  # never searched
    ]
    brief = [BriefGroup(heading="All", game_ids=[1, 2, 3, 4, 5, 6, 7, 999])]
    result = check(good_answer(mentions=mentions, brief=brief))
    assert result["check_problems"] == []  # a mention never costs a fix round
    kept = result["recommendations"]
    assert [m.title for m in kept.mentions] == ["Tunic"]
    assert kept.brief[0].game_ids == [1, 2, 3, 4, 5, 6]  # the brief names only shown games


# Fix rounds: what happens to a broken answer


def test_a_broken_answer_goes_back_to_the_agent(check):
    result = check(good_answer(), reviewed=[2])
    feedback = result["messages"][0]
    assert feedback.name == CHECK_FEEDBACK
    assert "already reviewed Celeste" in feedback.content
    assert result["fix_attempts"] == 1
    assert nodes.route_after_check({**result, "messages": [feedback]}) == nodes.AGENT


def test_after_two_fix_rounds_the_answer_stands(check):
    result = check(good_answer(), reviewed=[2], fix_attempts=nodes.MAX_FIX_ATTEMPTS)
    assert "messages" not in result  # a late answer beats no answer
    assert result["check_problems"]  # the problems are still recorded
    # the last message is the agent's own answer, so the graph ends
    assert nodes.route_after_check({**result, "messages": [AIMessage("The picks…")]}) == END


def test_past_the_deadline_the_answer_stands(check):
    late = time.time() - nodes.FIX_DEADLINE - 1
    result = check(good_answer(), reviewed=[2], started_at=late)
    assert "messages" not in result


# An answer to a question, not a list ("is there a game out today?" sent to find by the screen)


def answered_in_words(monkeypatch, looked_up, force_find=False):
    """The check on an answer with no games, after a turn that did or didn't look games up."""
    monkeypatch.setattr(nodes, "load_player_game_ids", lambda user_id: [])
    web = ToolMessage(content="Web results: nothing big out today.", name="search_web", tool_call_id="web")
    turn = [HumanMessage("is there a game that was released today?"), web]
    if looked_up:
        turn.append(search_result(CATALOG))
    state = {"messages": turn, "recommendations": answer(), "force_find": force_find, "started_at": time.time()}
    return nodes.check_answer(state, {"configurable": {"user_id": "player-1"}})


def test_a_question_answered_in_words_stands(monkeypatch):
    result = answered_in_words(monkeypatch, looked_up=False)
    assert result == {"check_problems": [], "recommendations": None}  # no fix round, no cards


def test_no_games_after_looking_games_up_is_still_sent_back(monkeypatch):
    result = answered_in_words(monkeypatch, looked_up=True)
    assert "Recommend exactly 5 games (you gave 0)." in result["check_problems"]


def test_a_card_button_always_wants_games(monkeypatch):
    result = answered_in_words(monkeypatch, looked_up=False, force_find=True)
    assert "Recommend exactly 5 games (you gave 0)." in result["check_problems"]
