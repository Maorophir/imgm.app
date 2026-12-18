"""
The graph's nodes: the agent (model + tools), the formatter (answer → cards) and
the checker (plain code that enforces the rules a prompt can only ask for).
"""

import logging
import os
import re
import time
import unicodedata
from datetime import datetime
from uuid import uuid4

from langchain_ollama import ChatOllama
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END
from langsmith import traceable
from typesafe_sdk import RetryPolicy, TypeSafeClient

from imgm_ai.agent.prompts import CHAT_PROMPT, FIRST_CHAT_PROMPT, FORMAT_PROMPT, SCREEN_PROMPT, build_system_prompt, today_note
from imgm_ai.agent.schemas import ROUTE_QUESTION, LANGUAGE_QUESTION, Recommendations, Screening
from imgm_ai.agent.state import (
    CHECK_FEEDBACK,
    GAME_LENGTH_TEXT,
    RecommenderState,
    current_turn,
    fits_length,
    is_player_question,
)
from imgm_ai.agent.tools import FAMILY_SECTIONS, TOOLS, get_release_date, hours_text, search_web, steam_may_suggest
from imgm_ai.data.db import load_player_game_ids, load_steam_games
from imgm_ai.models.llm import get_model

# Created once, and told which tools exist. Without bind_tools the model
# can't ask for them.
model = get_model(lambda m: m.bind_tools(TOOLS))
# The same model with NO tools, for writing once an answer's lookups are over (see
# write_without_tools: switching the tools off with tool_choice="none" didn't hold)
plain_model = get_model()

log = logging.getLogger("imgm_ai.agent")

SCREEN = "screen"
CHAT = "chat"
AGENT = "agent"
# Must be exactly "tools": that's the name tools_condition routes to
TOOLS_NODE = "tools"
FORMAT = "format"
CHECK = "check"

GAMES_PER_ANSWER = 5
MAX_FIX_ATTEMPTS = 2  # how many times the agent may be sent back to fix its answer

# Budgets per answer, so an impossible request ends with the best answer so far
# instead of searching until the server cuts it off (normal answers: 7-15 lookups)
LOOKUP_BUDGET = 16  # tool calls (searches, review lookups…)
ANSWER_DEADLINE = 150  # seconds: past this, no more lookups, write the answer now
FIX_DEADLINE = 120  # seconds: past this, the check stops sending answers back
OUT_OF_BUDGET = """

<budget>
You've used this answer's lookup budget. Don't look anything else up: write your
answer now with the games you already verified with search_games. If fewer than
5 of them fit, recommend the ones that do and say so honestly.
</budget>"""
MIN_POPULARITY = 10  # IGDB ratings + hype below this = practically unknown
MAX_SERIES_PICKS = 1  # games from a named game's series (its sequels, prequels, spin-offs)
MAX_FAMILY_PICKS = 3  # from its series and studio together: the other picks are discoveries
MAX_MENTIONS = 4  # honorable mentions under the cards

# Which game platforms each Tune it choice can play (backward compatibility)
PLAYS_ON = {
    "PC": {"PC"},
    "PlayStation 5": {"PlayStation 5", "PlayStation 4"},
    "Xbox Series X|S": {"Xbox Series X|S", "Xbox One"},
    "Nintendo Switch": {"Nintendo Switch"},
}

# The format node needs no tools: it only reshapes the answer into Recommendations.
# Normally ~5s, all at once (not streamed): past 25s the model is stuck, so the next takes over
formatter = get_model(lambda m: m.with_structured_output(Recommendations), timeout=25)

# The screen node: one small call that decides what a message needs.
# include_raw: when the reply isn't the expected form (a small model may write just
# "no"), we still get its raw text instead of an error
# The local model (Gemma on Ollama) answers the screen's form properly through tool
# calling; Ollama's default (a JSON schema) got a bare "chat" back, which still worked
# (see screen_question) but left a failed step in every trace
screener = get_model(
    lambda m: m.with_structured_output(
        Screening, include_raw=True, **({"method": "function_calling"} if isinstance(m, ChatOllama) else {})
    ),
    timeout=15,  # a one-word decision, normally ~1s
)
FIND, CHAT_ROUTE, OFF_TOPIC = "find", "chat", "off_topic"

# The off-topic reply, fixed (no model call), in the player's language. English for any
# language not listed here.
DECLINES = {
    "english": "I can only help with games. Tell me what you're in the mood to play, and "
    "I'll find you something great.",
    "hebrew": "אני כאן רק בשביל משחקים. ספרו לי מה מתחשק לכם לשחק, ואמצא לכם משהו מעולה.",
}
DEFAULT_DECLINE = DECLINES["english"]

# Jev (TypeSafe) screens first: ~0.2s, against Gemini's 1-3s. One quick try and no
# retries, because Gemini is the fallback. Without a key, Gemini screens alone.
jev = (
    TypeSafeClient(timeout=3, retry=RetryPolicy(max_retries=0))
    if os.getenv("TYPESAFE_API_KEY", "").strip()
    else None
)
# How likely Jev's route must be before we act on it; below, Gemini decides (TypeSafe's
# "routing by probability"). Refusing a player is the costly mistake, so off_topic needs
# more: "you're useless" came 0.76 off_topic. Find and chat keep the old bar (confidence
# 0.7 was probability 0.8: for three options, confidence rescales the top probability).
JEV_SURE = {FIND: 0.8, CHAT_ROUTE: 0.8, OFF_TOPIC: 0.9}


def jev_is_sure(route) -> bool:
    """Is Jev's route answer likely enough to act on?"""
    return route.probabilities[route.choice] >= JEV_SURE[route.choice]


def searched_before(messages: list) -> bool:
    """Has this chat already looked games up (so there are picks to talk about)?

    Worked out from the history itself: every answer with picks ran search_games.
    """
    earlier = messages[: len(messages) - len(current_turn(messages))]
    return any(isinstance(m, ToolMessage) and m.name == "search_games" for m in earlier)


def jev_state(latest: str, earlier: str | None, reply: str, picked: bool) -> dict:
    """What Jev sees: the last exchange in order, as a person would read it.

    Play Next's reply matters: "ok ok something exciting" after a weather question is
    unclear, after "I only help with games, what would you like to play?" it isn't.
    Whether games were suggested is a fact code already knows, so Jev is told it.
    """
    if earlier is None:
        return {"player's latest message": latest, "earlier conversation": "none: this is their first message"}
    return {
        "player's earlier message": earlier,
        "Play Next's reply": reply or "(no reply)",
        "player's latest message": latest,
        "games suggested so far": "yes" if picked else "none yet",
    }


@traceable(name="jev_screen")
def jev_screen(state: dict) -> tuple[str, str] | None:
    """Jev's verdict on a message (state from jev_state): (route, language) when it's sure,
    else None (Gemini decides)."""
    if jev is None:
        return None
    try:
        result = jev.system_one(state=state, questions={"route": ROUTE_QUESTION, "language": LANGUAGE_QUESTION})
    except Exception:
        log.warning("Jev failed; Gemini screens instead", exc_info=True)
        return None
    route = result.choices["route"]
    if not jev_is_sure(route):
        return None
    return route.choice, result.choices["language"].choice


def screen_question(state: RecommenderState) -> dict:
    """The screen node, before the agent: what does the latest message need?

      find       search and recommend: the first request, the card buttons, or a
                 follow-up that asks for different/more games ("find others")
      chat       a short answer about the picks so far ("why that one?", "thanks!"):
                 no search, the picks stay as they are
      off_topic  "I only help with games", and the run ends there

    Jev decides first (jev_screen), and Gemini when Jev is unsure or down. Code makes the
    call that must never go wrong: a card button always finds. A chat before any picks
    ("hi!") stays a chat: the chat node then asks what they'd like to play, instead of
    five games nobody asked for. If the screen itself fails, the message is searched for:
    a real player is never blocked.
    """
    if state.get("force_find"):
        return {"route": FIND}
    questions = [m.text for m in state["messages"] if is_player_question(m)]
    latest = questions[-1] if questions else ""
    earlier = questions[-2] if len(questions) > 1 else None

    messages = state["messages"]
    seen = jev_state(latest, earlier, previous_answer(messages), searched_before(messages))
    verdict = jev_screen(seen)  # (route, language), or None when Gemini should decide
    route, language = verdict or (None, "english")
    reply = DECLINES.get(language, DEFAULT_DECLINE)
    if route is None:
        prompt = SCREEN_PROMPT.format(latest=latest, earlier=earlier or "None: this is their first message.")
        try:
            result = screener.invoke([HumanMessage(content=prompt)])
        except Exception:
            log.warning("The screen failed; searching as usual", exc_info=True)
            return {"route": FIND}
        verdict = result["parsed"]
        if verdict is None:  # not the form: read a plain "no" / "chat" answer instead
            raw = getattr(result["raw"], "text", "").strip().lower()
            route = OFF_TOPIC if raw.startswith(("no", "off")) else CHAT_ROUTE if raw.startswith("chat") else FIND
            verdict = Screening(route=route)
        route, reply = verdict.route, verdict.reply

    if route != OFF_TOPIC:
        return {"route": route}

    text = reply.strip()
    if len(text) < 20:  # a weak model sometimes writes just "no": use the standard line
        text = DEFAULT_DECLINE
    return {"route": OFF_TOPIC, "messages": [AIMessage(content=text, name=OFF_TOPIC)]}


def route_after_screen(state: RecommenderState) -> str:
    """After the screen: search (agent), answer (chat), or stop (off topic)."""
    return {OFF_TOPIC: END, CHAT_ROUTE: CHAT}.get(state.get("route"), AGENT)


# The chat node's tools, for facts that changed since the model's memory: release dates from
# the catalog, anything else from the web. No search_games: it answers, it never builds a list.
CHAT_TOOLS = [get_release_date, search_web]
CHAT_TOOLS_NODE = "chat_tools"
chatter = get_model(lambda m: m.bind_tools(CHAT_TOOLS))
CHAT_REPLY = "chat_reply"  # names the chat node's answers


def chat_reply(state: RecommenderState) -> dict:
    """The chat node: a short answer to a follow-up about the picks, without searching.

    It sees the conversation like the agent does (past turns condensed), so it knows
    the games it recommended and why. The picks themselves stay as they were. Before
    any picks ("hi!"), it answers and asks what they'd like to play (FIRST_CHAT_PROMPT).
    """
    prompt = CHAT_PROMPT if searched_before(state["messages"]) else FIRST_CHAT_PROMPT
    system = prompt + today_note()
    # One lookup round at most, then answer (keeps a chat fast and the web credits bounded)
    if any(isinstance(m, ToolMessage) for m in current_turn(state["messages"])):
        response = write_without_tools(system, state["messages"])
    else:
        response = chatter.invoke([SystemMessage(content=system)] + model_context(state["messages"]))
        if response.tool_calls:
            return {"messages": [response]}  # look up first: the graph runs it, then comes back here
    return {"messages": [AIMessage(content=response.text, name=CHAT_REPLY, id=response.id)]}


def call_model(state: RecommenderState) -> dict:
    """The agent node: show the model the rules + the conversation, return its reply.

    The system prompt is added to a temporary list for this call only. It is
    never saved in the state, so the state stays a clean record of the
    conversation and the prompt can change without touching old chats.
    The reply is either an answer or a request for tools (tool_calls).
    """
    prompt = build_system_prompt(
        state.get("preferences", {}), state.get("rejected", [])
    )
    if out_of_budget(state):  # no more lookups: the answer, written with what it has
        response = write_without_tools(prompt + OUT_OF_BUDGET, state["messages"])
    else:
        response = model.invoke([SystemMessage(prompt)] + model_context(state["messages"]))
        response = with_web_search(response, state["messages"])
    return {"messages": [response]}  # just the new message: add_messages appends it


def write_without_tools(system: str, messages: list) -> AIMessage:
    """An answer with no more lookups, from what this turn already looked up.

    Switching the tools off (tool_choice="none") isn't enough: Vertex's Gemini ignores it
    once the conversation has tool calls, and keeps looking things up (found 2026-12-18,
    3 of 3 in a test). So this model has no tools at all, and sees no tool calls to copy:
    the lookups' results come as plain text in the system prompt. Only the model's input
    changes; the state keeps every real result, which the check reads.
    """
    looked_up = "\n\n".join(
        f"{m.name}:\n{m.text}" for m in current_turn(messages) if isinstance(m, ToolMessage)
    )
    plain = [
        m
        for m in model_context(messages)
        if not isinstance(m, ToolMessage) and not (isinstance(m, AIMessage) and m.tool_calls)
    ]
    # Said outright: the prompt names the tools, and Gemini 3.6 Flash, given none, tried to
    # call one anyway (an empty answer, finish reason MALFORMED_FUNCTION_CALL, 3 of 3)
    system += (
        f"\n\n<what_you_looked_up>\n{looked_up}\n</what_you_looked_up>"
        "\n\n<lookups_done>Your lookups for this answer are over and you have no tools now. "
        "Don't try to look anything up: answer in words, from what you looked up above and "
        "what you know.</lookups_done>"
    )
    for _ in range(2):  # an empty answer gets one more try: the player must get words
        response = plain_model.invoke([SystemMessage(system)] + plain)
        if response.text.strip():
            break
        log.warning("Play Next: the writer answered nothing (%s)", response.response_metadata.get("finish_reason"))
    return response


def with_web_search(response: AIMessage, messages: list) -> AIMessage:
    """Every answer starts from the web: the model's memory stops in early 2026, and when it
    skips searching it calls released games "upcoming" and misses the new ones.

    The prompt asks for search_web in the first round; this enforces it. When the model's
    first round of lookups leaves it out, a search is added to that round, made from the
    player's question and the year (the model's own query is better, so it's only a backup).
    A reply without lookups is left alone: it isn't a lookup round.
    """
    turn = current_turn(messages)
    looked_up = any(isinstance(m, AIMessage) and m.tool_calls for m in turn)
    calls = response.tool_calls
    if looked_up or not calls or any(c["name"] == "search_web" for c in calls):
        return response
    query = f"{turn[0].text} best games {datetime.now().year}"
    log.info("Play Next: no web search in the first round, added one: %r", query)
    search = {"name": "search_web", "args": {"query": query}, "id": f"web-{uuid4().hex[:12]}", "type": "tool_call"}
    return response.model_copy(update={"tool_calls": [*calls, search]})


def seconds_into_answer(state: RecommenderState) -> float:
    """How long this answer has been running (0 for chats saved before the budget)."""
    started = state.get("started_at")
    return time.time() - started if started else 0.0


def out_of_budget(state: RecommenderState) -> bool:
    """Has this answer used up its lookups or its time? (see LOOKUP_BUDGET)"""
    turn = current_turn(state["messages"])
    lookups = sum(len(m.tool_calls) for m in turn if isinstance(m, AIMessage))
    return lookups >= LOOKUP_BUDGET or seconds_into_answer(state) > ANSWER_DEADLINE


def model_context(messages: list) -> list:
    """What the agent sees: past turns condensed, the current turn in full.

    The state keeps everything (the checkpointer saves it all), but old tool calls,
    tool results and check feedback are clutter for the next question: they slow
    every model call down and pull a small model off topic. So each past turn is
    shown as just the player's question + the agent's final answer.
    """
    starts = [i for i, message in enumerate(messages) if is_player_question(message)]
    if len(starts) <= 1:
        return messages  # first turn: nothing to condense

    context = []
    for begin, end in zip(starts, starts[1:]):  # every finished turn
        turn = messages[begin:end]
        context.append(turn[0])  # the player's question
        answers = [
            m
            for m in turn
            if isinstance(m, AIMessage) and not m.tool_calls and m.text.strip()
        ]
        if answers:
            context.append(answers[-1])  # the final (possibly fixed) answer
    return context + messages[starts[-1] :]  # the current turn, untouched


# The tools whose result lines ("- [id 478] The Witcher 2 (2011) · …") verify a game
VERIFYING_TOOLS = {"search_games", "get_game_family"}


def verified_games(messages: list) -> dict[int, str]:
    """Every game search_games or get_game_family returned in this conversation: {id: result line}.

    A game counts as verified only if it appeared in one of their results (same line format).
    """
    games = {}
    for message in messages:
        if isinstance(message, ToolMessage) and message.name in VERIFYING_TOOLS:
            for line in message.text.splitlines():
                if match := re.match(r"- \[id (\d+)\]", line):
                    games[int(match.group(1))] = line
    return games


def game_families(messages: list) -> list[dict]:
    """The families get_game_family listed in this conversation, one per game it was asked
    about: [{"of": "The Witcher 3: Wild Hunt", "id": 1942, "series": {80, 478, …}, "studio": {1877}}].

    Read from the tool's own headings (FAMILY_SECTIONS), so a game counts as "series" only
    if it was listed under that game's series.
    """
    sections = {heading: key for key, heading in FAMILY_SECTIONS.items()}
    families = []
    for message in messages:
        if not (isinstance(message, ToolMessage) and message.name == "get_game_family"):
            continue
        lines = message.text.splitlines()
        title = re.match(r"The family of (.+?) \[id (\d+)\]", lines[0]) if lines else None
        if not title:
            continue  # "No game with id … in the catalog."
        family = {"of": title.group(1), "id": int(title.group(2)), "series": set(), "studio": set()}
        section = None
        for line in lines[1:]:
            section = sections.get(line, section)  # a heading starts a new section
            if section in ("series", "studio") and (match := re.match(r"- \[id (\d+)\]", line)):
                family[section].add(int(match.group(1)))
        families.append(family)
    return families


def line_title(search_line: str) -> str:
    """The game's title in a search_games line: "- [id 1] Hades (2020) · …" → "Hades".
    An undated game's line says "(?)" in place of the year: that's not part of the title either."""
    match = re.match(r"- \[id \d+\] (.+?)(?: \((?:\d{4}|\?)\))?(?: ·|$)", search_line)
    return match.group(1) if match else ""


def same_title(a: str, b: str) -> bool:
    """Equal titles, ignoring case, accents and punctuation ("Ghost of Yotei" = "Ghost of Yōtei")."""

    def plain(title: str) -> str:
        letters = (
            unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
        )
        return re.sub(r"[^a-z0-9]+", " ", letters.lower()).strip()

    return bool(plain(a)) and plain(a) == plain(b)


def fix_game_ids(
    recommendations: Recommendations, verified: dict[int, str]
) -> Recommendations:
    """Cards whose id belongs to another game get the right id, when the title says which.

    The formatter copies ids from the verified list and sometimes takes a neighbour's
    (e.g. "Horizon Forbidden West" with a DLC's id). An exact title match among the
    verified games repairs it without a model call; anything less (a DLC whose name
    merely starts the same) is left for the check to send back.
    """
    for card in [*recommendations.games, *recommendations.mentions]:
        if same_title(card.title, line_title(verified.get(card.game_id, ""))):
            continue
        matches = [
            gid
            for gid, line in verified.items()
            if same_title(card.title, line_title(line))
        ]
        if len(matches) == 1:
            card.game_id = matches[0]
    return recommendations


def game_hours(search_line: str) -> float | None:
    """The hours to beat in a search_games line ("… about 2.5h to beat …"), or None."""
    match = re.search(r"about ([\d.]+)h to beat", search_line)
    return float(match.group(1)) if match else None


def game_platforms(search_line: str) -> set[str]:
    """The platforms in a search_games line (its 3rd " · " part)."""
    parts = search_line.split(" · ")
    return set(parts[2].split(", ")) if len(parts) > 2 else set()


def plays_on(platforms: set[str], wanted: list[str]) -> bool:
    """Can the player play a game with these platforms on any of theirs?"""
    return any(platforms & PLAYS_ON.get(choice, {choice}) for choice in wanted)


def is_little_known(search_line: str) -> bool:
    """Practically unknown on IGDB: almost no ratings and not hyped."""
    match = re.search(r"· (\d+) IGDB ratings(, hyped)?", search_line)
    if not match:
        return False  # older lines without popularity: don't guess
    return not match.group(2) and int(match.group(1)) < MIN_POPULARITY


def previous_answer(messages: list) -> str:
    """The guide's final answer to the player's previous question ("" on the first turn)."""
    starts = [i for i, message in enumerate(messages) if is_player_question(message)]
    if len(starts) < 2:
        return ""
    turn = messages[starts[-2] : starts[-1]]
    answers = [m for m in turn if isinstance(m, AIMessage) and not m.tool_calls and m.text.strip()]
    return answers[-1].text if answers else ""


def format_answer(state: RecommenderState) -> dict:
    """The format node: the guide's written answer → structured cards (Recommendations).

    A separate, tool-free model call with a compact input: the answer text plus
    the list of verified games to copy ids from.
    """
    answer = state["messages"][-1].text
    verified = "\n".join(verified_games(state["messages"]).values()) or "(none)"
    # What the player asked for in this conversation (e.g. "shorter ones please"),
    # so the formatter can tell the check about a length limit
    requests = "\n".join(
        f"- {m.text}" for m in state["messages"] if is_player_question(m)
    )
    prompt = FORMAT_PROMPT.format(
        answer=answer,
        verified_games=verified,
        requests=requests,
        previous_answer=previous_answer(state["messages"]) or "(none: this is the first answer)",
    )
    recommendations = formatter.invoke([HumanMessage(content=prompt)])
    if not recommendations:
        return {"recommendations": recommendations}
    # a wrong id with a right title is repaired here, for free
    recommendations = fix_game_ids(recommendations, verified_games(state["messages"]))
    # "I already played the first two": remembered like "Not for me" (the reducer adds
    # them), so the check replaces them now and later answers never bring them back.
    # Only real, verified games count.
    known = verified_games(state["messages"])
    played = [
        {"game_id": g.game_id, "title": g.title}
        for g in recommendations.played
        if g.game_id in known
    ]
    return {"recommendations": recommendations, "rejected": played}


def check_answer(state: RecommenderState, config: RunnableConfig) -> dict:
    """The check node: plain code that enforces the rules a prompt can only ask for.

    5 different games, each verified by search_games, none already played, none the
    player rejected, none longer than the player asked for (max_hours), all playable on
    the player's platforms, none practically unknown, none graded a weak fit by the
    formatter (first check only), exactly one Best Pick, and the player's Steam menu
    (a game they played on Steam only under their rules, at most max_library picks from
    their library). Problems go back to the agent as a message to fix.
    """
    recommendations = state.get("recommendations")
    games = recommendations.games if recommendations else []
    # An answer to a question, not a list: the screen sent a question of fact ("is there a
    # game out today?") to find, and the agent answered it in words without looking up a
    # single game. Demanding five games turned a right answer into five unrelated ones
    # (production, 2026-12-18), so it stands as a reply, with no cards. A card button
    # (force_find) always wants a replacement, so it never counts.
    looked_up_games = any(
        isinstance(m, ToolMessage) and m.name in VERIFYING_TOOLS for m in current_turn(state["messages"])
    )
    if not games and not looked_up_games and not state.get("force_find"):
        return {"check_problems": [], "recommendations": None}
    verified = verified_games(state["messages"])
    user_id = config.get("configurable", {}).get("user_id")
    played = set(load_player_game_ids(user_id)) if user_id else set()
    rejected = {game["game_id"] for game in state.get("rejected", [])}
    lengths = (
        state.get("preferences", {}).get("game_length") or []
    )  # their Tune it picks
    if isinstance(lengths, str):  # chats saved before it became a list
        lengths = [lengths]
    if recommendations and recommendations.length_set_aside:
        lengths = []  # the player's message beat their length answer (see the prompt)
    wanted = " or ".join(GAME_LENGTH_TEXT[length] for length in lengths)
    max_hours = recommendations.max_hours if recommendations else None  # "shorter ones"
    wanted_platforms = state.get("preferences", {}).get("platforms") or []
    attempts = state.get("fix_attempts", 0)

    problems = []
    if len(games) != GAMES_PER_ANSWER:
        problems.append(
            f"Recommend exactly {GAMES_PER_ANSWER} games (you gave {len(games)})."
        )
    ids = [game.game_id for game in games]
    if len(set(ids)) != len(ids):
        problems.append("Each game may appear only once.")
    for game in games:
        if game.game_id not in verified:
            problems.append(f"{game.title} was not verified with search_games.")
        if game.game_id in played:
            problems.append(f"The player already reviewed {game.title}: replace it.")
        if game.game_id in rejected:
            problems.append(
                f"The player doesn't want {game.title} (they said 'Not for me' or that "
                "they already played it): replace it."
            )
        line = verified.get(game.game_id, "")
        # An id that belongs to another game (fix_game_ids couldn't tell which one)
        if line and not same_title(game.title, line_title(line)):
            problems.append(
                f"{game.title}: the id you gave ({game.game_id}) belongs to "
                f"{line_title(line)}. Use {game.title}'s own id from search_games."
            )
            continue  # the rest of the rules would judge the wrong game
        if (
            line
            and wanted_platforms
            and not plays_on(game_platforms(line), wanted_platforms)
        ):
            problems.append(
                f"{game.title} isn't playable on the player's platforms "
                f"({', '.join(wanted_platforms)}): replace it."
            )
        if line and is_little_known(line):
            problems.append(
                f"{game.title} is practically unknown (almost no ratings anywhere): "
                "replace it with a better-known game."
            )
        # The formatter's severe self-grade. Only enforced on the first check, so this
        # judgment costs at most one extra round
        if attempts == 0 and game.fit == "weak":
            problems.append(
                f"{game.title} looks like a weak fit "
                f"({game.fit_note or 'not what the player asked for'}): replace it."
            )
        # Length: the player's limits (their game_length answers, or what they asked
        # for in words), checked against the real hours from search_games
        hours = game_hours(verified.get(game.game_id, ""))
        if hours and not fits_length(hours, lengths):
            problems.append(
                f"{game.title} takes about {hours:g}h to beat, but the player wants "
                f"{wanted} games: replace it with one that fits."
            )
        if hours and max_hours and hours > max_hours:
            problems.append(
                f"{game.title} takes about {hours:g}h to beat, but the player wants games "
                f"under {max_hours:g}h: replace it with a shorter one."
            )
    # The player's Steam menu (server.py SteamChoice): a game from their library is a pick
    # only under their rules (steam_may_suggest, the same rule the tool told the model),
    # and at most max_library picks come from their library
    steam = config.get("configurable", {}).get("steam") or {}
    if user_id and steam.get("use"):
        try:
            library = {g["game_id"]: g for g in load_steam_games(user_id) if g["game_id"]}
        except Exception:  # unreadable: the tool told the model to go without it too
            log.exception("Steam library could not be read for the check")
            library = {}
        for game in games:
            mine = library.get(game.game_id)
            if mine and not steam_may_suggest(mine, steam, game_hours(verified.get(game.game_id, ""))):
                how = f"played {game.title} for {hours_text(mine['minutes'])}" if mine["minutes"] else f"owns {game.title}"
                problems.append(f"The player {how} on Steam, and their Steam settings rule it out: replace it.")
        from_library = [g.title for g in games if g.game_id in library]
        most = steam.get("max_library", 2)
        if most and len(from_library) > most:
            problems.append(
                f"{', '.join(from_library)} are all in the player's Steam library, but they want at most "
                f"{most} of those: keep the best {most} and replace the others with games they don't own."
            )
    # The game the player named ("like Valorant"): they play it already
    named = {family["id"]: family["of"] for family in game_families(state["messages"])}
    for game in games:
        if game.game_id in named:
            problems.append(
                f"{game.title} is the game the player named: they already play it. Replace it."
            )
    # A named game's family: at most one game from its series, and at most 3 from its
    # series and studio together, so the rest are discoveries (unless the player asked
    # for the series or the studio itself)
    if not (recommendations and recommendations.asked_for_series):
        for family in game_families(state["messages"]):
            series = [g.title for g in games if g.game_id in family["series"]]
            kin = [g.title for g in games if g.game_id in family["series"] | family["studio"]]
            if len(series) > MAX_SERIES_PICKS:
                problems.append(
                    f"{' and '.join(series)} are all from {family['of']}'s series: keep the "
                    "best one and replace the others with games from elsewhere."
                )
            if len(kin) > MAX_FAMILY_PICKS:
                problems.append(
                    f"{len(kin)} picks ({', '.join(kin)}) are from {family['of']}'s series or "
                    f"studio: keep at most {MAX_FAMILY_PICKS} and replace the rest with games "
                    "from elsewhere."
                )
    if sum(game.best_pick for game in games) != 1:
        problems.append("Mark exactly one game as the Best Pick.")

    # Honorable mentions: only the ones that pass the same rules stay
    cleaned = {}
    if recommendations:
        mentions = good_mentions(
            recommendations,
            verified,
            played | rejected,
            wanted_platforms,
            lengths,
            max_hours,
            game_families(state["messages"]),
        )
        # The brief only names games that are shown (a card or a kept mention), each once
        shown = [g.game_id for g in recommendations.games] + [m.game_id for m in mentions]
        seen, brief = set(), []
        for group in recommendations.brief:
            ids = [i for i in group.game_ids if i in shown and i not in seen]
            seen.update(ids)
            if ids:
                brief.append(group.model_copy(update={"game_ids": ids}))
        cleaned = {
            "recommendations": recommendations.model_copy(update={"mentions": mentions, "brief": brief})
        }

    # Past the deadline, the answer stands as it is: a late answer beats no answer
    if (
        problems
        and attempts < MAX_FIX_ATTEMPTS
        and seconds_into_answer(state) < FIX_DEADLINE
    ):
        feedback = HumanMessage(
            name=CHECK_FEEDBACK,
            content="[Automatic check] Your answer has problems:\n- "
            + "\n- ".join(problems)
            + "\nFix them (verify new games with search_games if needed), then write the full answer again."
            # The player never saw the rejected draft: an answer that says "I swapped out
            # the battle royale" would be about a list they've never seen
            + " The player never saw the answer you're fixing, so write it as your first"
            " answer to their request: don't mention this check, a previous list, or which"
            " games you kept, swapped or replaced.",
        )
        return {
            "messages": [feedback],
            "check_problems": problems,
            "fix_attempts": attempts + 1,
        }
    return {"check_problems": problems, **cleaned}


def good_mentions(
    recommendations: Recommendations,
    verified: dict[int, str],
    unwanted: set[int],
    platforms: list[str],
    lengths: list[str],
    max_hours: float | None,
    families: list[dict],
) -> list:
    """The honorable mentions that pass the cards' rules, at most MAX_MENTIONS.

    The rest are dropped quietly: a mention is an extra, not worth a fix round. A mention
    can't repeat a card or another mention, and doesn't get past the series limit (a
    second Witcher game can't come back as a mention).
    """
    taken = {card.game_id for card in recommendations.games}
    kept = []
    for mention in recommendations.mentions:
        line = verified.get(mention.game_id, "")
        hours = game_hours(line)
        named = any(mention.game_id == family["id"] for family in families)
        too_much_series = not recommendations.asked_for_series and any(
            mention.game_id in family["series"]
            and len(taken & family["series"]) >= MAX_SERIES_PICKS
            for family in families
        )
        if (
            not line
            or not same_title(mention.title, line_title(line))
            or mention.game_id in taken
            or mention.game_id in unwanted
            or (platforms and not plays_on(game_platforms(line), platforms))
            or is_little_known(line)
            or (hours and not fits_length(hours, lengths))
            or (hours and max_hours and hours > max_hours)
            or too_much_series
            or named
        ):
            continue
        kept.append(mention)
        taken.add(mention.game_id)
        if len(kept) == MAX_MENTIONS:
            break
    return kept


def route_after_check(state: RecommenderState) -> str:
    """Back to the agent if the check sent feedback; otherwise done."""
    sent_feedback = state.get("check_problems") and isinstance(
        state["messages"][-1], HumanMessage
    )
    return AGENT if sent_feedback else END
