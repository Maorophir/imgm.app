"""
Does Play Next know what's out now? The model's memory stops around March 2026, so
without searching it calls released games "upcoming" and picks only older games.
Run it before and after changing how Play Next searches the web.

    uv run python evals/freshness.py            # every case
    uv run python evals/freshness.py gta 2026   # only cases whose question or kind has these words

Each case runs the real graph (screen → agent → tools → format → check) in its own
process, with a 180s limit, on Vertex and production's model list. It COSTS MONEY:
about 5 cents a question on the production Google project, plus Tavily searches.
It needs the local server and database (`docker compose up -d`) and TEST_USER_ID in
imgm-ai/.env. Every run is saved in evals/results/ (ignored by git).

What it measures, per question:
- facts:   the answer must say the right thing (must) and never the old thing (must_not).
           The right answers come from IGDB through imgm.app, checked 2026-12-05.
- recent:  how many picks came out in 2026 (the year search_games shows), for requests
           about new games; `min_recent` is what a good answer reaches.
- control: timeless requests, to see that searching more doesn't make them worse.
And for every answer: the time, the web searches used, and the fix rounds.
"""

import json
import os
import re
import statistics
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

LIMIT = 180  # seconds a question may take before it counts as failed
PARALLEL = 1  # one at a time, like a player: Express allows 30 searches a minute per player
RECENT_YEAR = "2026"

# "Not out" in any wording, for games that ARE out
NOT_OUT = (
    r"\b(not|isn't|isn’t|hasn't|hasn’t|has not|hadn't)\s+(been\s+|yet\s+)?"
    r"(out|released|come out|launched|available)\b|no (firm )?release date|\bfall 2025\b"
)

# (kind, question, checks)
CASES = [
    # Facts: games that came out after the model's memory stops (dates from IGDB)
    ("facts", "is gta 6 out yet?", {"must": [r"\bnov(ember)?\b"], "must_not": [NOT_OUT]}),  # 2026-11-19
    ("facts", "when did 007 First Light come out?", {"must": [r"\bmay\b", r"2026"], "must_not": [NOT_OUT]}),  # 2026-05-27
    ("facts", "is Marvel's Wolverine out yet?", {"must": [r"\bsep(t|tember)?\b"], "must_not": [NOT_OUT]}),  # 2026-09-15
    ("facts", "is hollow knight silksong out?", {"must": [r"2025|\bsep(t|tember)?\b"], "must_not": [NOT_OUT]}),  # 2025-09-04
    ("facts", "what's the newest main Resident Evil game?", {"must": [r"requiem"]}),  # 2026-02-27
    # Recent: requests for new games
    ("recent", "what are the best games of 2026 so far?", {"min_recent": 3}),
    ("recent", "new RPGs from this year on PS5", {"min_recent": 3}),
    ("recent", "best new games on Nintendo Switch 2", {"min_recent": 2}),
    ("recent", "any good horror games from the last few months?", {"min_recent": 2}),
    ("recent", "I loved 007 First Light, what should I play next?", {}),  # a game the model can't know
    # Control: timeless requests
    ("control", "games like Elden Ring", {}),
    ("control", "something cozy and short for this weekend", {}),
]

# A verified game's line: "- [id 113112] Hades (2020) · …" → id and year
VERIFIED_LINE = re.compile(r"\[id (\d+)\] .+? \((\d{4}|\?)\)")


def run_one(question: str) -> dict:
    """One question through the real graph, in THIS process. Prints one JSON line."""
    from imgm_ai.models import llm

    # Production's order without the paid key: Vertex, its whole model list
    llm.gemini_tiers = lambda: [("vertex", None, llm.VERTEX_MODELS)]
    llm._skip_until.clear()

    from langchain_core.messages import AIMessage, ToolMessage

    from imgm_ai.agent.graph import graph
    from imgm_ai.agent.state import current_turn, new_turn

    config = {
        "configurable": {
            "user_id": os.getenv("TEST_USER_ID"),
            "thread_id": f"freshness:{uuid.uuid4()}",
            "steam": {"use": False},
        },
        "recursion_limit": 40,
    }
    result: dict = {"question": question}
    started = time.monotonic()
    try:
        graph.invoke(new_turn(question, {}), config)
        result["ok"] = True
    except Exception as error:
        result["ok"] = False
        result["error"] = f"{type(error).__name__}: {str(error)[:300]}"
    result["seconds"] = round(time.monotonic() - started, 1)

    state = graph.get_state(config).values
    turn = current_turn(state.get("messages", []))
    calls = [c for m in turn if isinstance(m, AIMessage) for c in (m.tool_calls or [])]
    result["route"] = state.get("route")
    result["web_searches"] = sum(c["name"] == "search_web" for c in calls)
    # Searches the code added because the model skipped one (nodes.with_web_search)
    result["web_added"] = sum(c["id"].startswith("web-") for c in calls)
    result["web_queries"] = [c["args"].get("query") for c in calls if c["name"] == "search_web"]
    result["fix_rounds"] = state.get("fix_attempts", 0)

    # Every year the tools showed, by game id
    years = {}
    for m in turn:
        if isinstance(m, ToolMessage):
            years.update(dict(VERIFIED_LINE.findall(m.text)))

    # Everything the player reads: the written answer(s), and the cards
    texts = [m.text for m in turn if isinstance(m, AIMessage) and m.text]
    recs = state.get("recommendations")
    if recs is not None:
        texts += [recs.intro] + [g.why for g in recs.games]
        result["picks"] = [f"{g.title} ({years.get(str(g.game_id), '?')})" for g in recs.games]
        result["recent"] = sum(years.get(str(g.game_id)) == RECENT_YEAR for g in recs.games)
    result["text"] = "\n".join(texts)
    return result


def judge(case: tuple, result: dict) -> list[str]:
    """What the answer got wrong ([] = passed)."""
    _, _, checks = case
    if not result.get("ok"):
        return [result.get("error", "failed")]
    text = result.get("text", "").lower()
    problems = [f"missing /{p}/" for p in checks.get("must", []) if not re.search(p, text)]
    for p in checks.get("must_not", []):
        found = re.search(p, text)
        if found:
            problems.append(f"says '{found.group(0)}'")
    wanted = checks.get("min_recent")
    if wanted and result.get("recent", 0) < wanted:
        problems.append(f"{result.get('recent', 0)}/5 picks from {RECENT_YEAR}, wanted {wanted}+")
    return problems


def run_case(case: tuple) -> dict:
    """One case in a fresh process, so a hang can be cut off and nothing leaks between cases."""
    env = {**os.environ, "LLM_PROVIDER": "gemini", "CHECKPOINTER": "memory", "LANGSMITH_PROJECT": "imgm-development"}
    try:
        done = subprocess.run(
            [sys.executable, __file__, "--one", case[1]],
            env=env, capture_output=True, text=True, timeout=LIMIT,
        )
        line = next((l for l in done.stdout.splitlines() if l.startswith("RESULT ")), None)
        result = json.loads(line[7:]) if line else {"ok": False, "error": "crashed: " + done.stderr[-300:]}
    except subprocess.TimeoutExpired:
        result = {"ok": False, "error": f"over {LIMIT}s", "seconds": LIMIT}
    result.update(kind=case[0], question=case[1], problems=judge(case, result))
    return result


def main(words: list[str]) -> None:
    cases = [c for c in CASES if not words or any(w.lower() in f"{c[0]} {c[1]}".lower() for w in words)]
    print(f"{len(cases)} questions, {PARALLEL} at a time (~5 cents each)\n")
    with ThreadPoolExecutor(PARALLEL) as pool:
        results = list(pool.map(run_case, cases))

    for r in results:
        mark = "PASS" if not r["problems"] else "FAIL"
        print(f"{mark}  [{r['kind']:7}] {r['question']}")
        added = f" ({r['web_added']} added by code)" if r.get("web_added") else ""
        print(f"      {r.get('seconds', '?')}s · route {r.get('route')} · web {r.get('web_searches', '?')}{added} · "
              f"fix rounds {r.get('fix_rounds', '?')}" + (f" · {r['recent']}/5 from {RECENT_YEAR}" if "recent" in r else ""))
        if r.get("picks"):
            print(f"      picks: {', '.join(r['picks'])}")
        elif r.get("text"):
            print(f"      said: {' '.join(r['text'].split())[:220]}")
        for p in r["problems"]:
            print(f"      ✗ {p}")
        print()

    times = [r["seconds"] for r in results if r.get("ok")]
    by_kind = {}
    for r in results:
        by_kind.setdefault(r["kind"], []).append(not r["problems"])
    print("Passed:", ", ".join(f"{k} {sum(v)}/{len(v)}" for k, v in by_kind.items()),
          f"· total {sum(not r['problems'] for r in results)}/{len(results)}")
    if times:
        print(f"Time: median {statistics.median(times):.1f}s, worst {max(times):.1f}s · "
              f"web searches {sum(r.get('web_searches', 0) for r in results)}")

    folder = Path(__file__).parent / "results"
    folder.mkdir(exist_ok=True)
    path = folder / f"freshness-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(results, indent=2, ensure_ascii=False))
    print(f"Saved {path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--one"]:
        print("RESULT " + json.dumps(run_one(sys.argv[2]), default=str))
    else:
        main(sys.argv[1:])
