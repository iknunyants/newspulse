"""Groups stories into threads: one per ongoing event, such as a war or an election."""
import json
import logging
from dataclasses import dataclass

from newspulse.config import settings
from newspulse.db.models import Thread
from newspulse.llm_client import LLMError, complete, parse_json

logger = logging.getLogger(__name__)


@dataclass
class Placement:
    thread_id: int | None  # None = the story starts a new thread
    title: str  # title for a new thread
    major: bool  # important enough to interrupt a reader who already follows the event

# Numbers of stories at which a thread's name is checked again: the first story often
# tells only a side of the event
RENAME_AT = frozenset(3 * 2**i for i in range(10))


def _describe(number: int, thread: Thread) -> str:
    lines = [f"{number}. {thread.title}"]
    lines += [f"   - major news so far: {event}" for event in thread.major_events]
    return "\n".join(lines)


async def place_story(event: str, threads: list[Thread]) -> Placement:
    """Find the thread a new story belongs to, and decide whether it is major.

    An unusable answer makes the story its own thread; raises LLMError if there is
    no answer.
    """
    numbered = "\n".join(_describe(i, t) for i, t in enumerate(threads, 1))
    prompt = (
        "You sort news stories into threads, so that a reader gets one thread per ongoing "
        "event instead of many separate messages.\n\n"
        f"Current threads:\n{numbered or '(none yet)'}\n\n"
        f"New story: {event}\n\n"
        "Return ONLY a JSON object with these keys:\n"
        '"thread": the number of the thread the story belongs to, or 0 if there is none. A '
        "thread covers everything that is part of its event or caused by it: developments, "
        "attacks and responses by any side, statements, reactions, talks, casualties, and "
        "effects on other countries, airports, shipping or prices. A war is one thread, also "
        "when it spreads to other countries. If several threads fit, take the broadest. "
        "Sharing only a country or a person with a thread is not enough.\n"
        '"title": if "thread" is 0, a short English name for the whole event, up to 7 words, '
        "that still fits when more news about it comes, otherwise \"\". For example \"US and "
        "Israeli war with Iran\" and not \"Explosions in Tehran\" or \"Iranian attack on "
        "Kuwait\". A subject area like \"Armenian economy\" is not an event.\n"
        '"major": true only for a turning point, which even a reader who gets an update every '
        "hour must know right now: a war starts or ends, a head of state or top commander is "
        "confirmed killed, another country enters the war, a deal is signed, a government "
        "falls, a result is announced. Most stories are false. Always false for statements, "
        "threats, reactions, plans, claims, new figures, for further strikes, attacks or "
        "explosions in a war that is already going on, and for anything the thread's major "
        "news so far already tells."
    )
    text = await complete(
        prompt, purpose="thread", model=settings.llm_model_stories, temperature=0, max_tokens=512
    )
    try:
        answer = parse_json(text)
        number, major = answer["thread"], answer.get("major") is True
        title = " ".join(str(answer.get("title") or "").split())[:100]
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
        logger.error("Unexpected thread answer: %r", text[:200])
        number, title, major = 0, "", False
    if type(number) is int and 1 <= number <= len(threads):
        return Placement(threads[number - 1].id, "", major)
    return Placement(None, title or event[:100], major)


async def improve_title(title: str, events: list[str]) -> str:
    """A name for the thread that fits all its stories. Keeps the title if in doubt."""
    listed = "\n".join(f"- {event}" for event in events)
    prompt = (
        f"A news thread is called \"{title}\". These are its stories so far, oldest first:\n"
        f"{listed}\n\n"
        "Is the name wrong for the thread as a whole? It is wrong only if it names something "
        "else than the main event: a single incident, place, statement or side effect, or "
        "fewer sides than take part. It is right if a reader would understand from it what "
        "these stories are about, even if you would word it differently.\n\n"
        "Return ONLY a JSON object with these keys:\n"
        '"wrong": true or false.\n'
        '"name": if wrong, a better name in English, up to 7 words, plain and neutral, like '
        '"US and Israeli war with Iran" or "Armenian parliamentary election"; otherwise "".'
    )
    try:
        text = await complete(
            prompt, purpose="thread name", model=settings.llm_model_stories, temperature=0,
            max_tokens=256,
        )
        answer = parse_json(text)
        name = " ".join(str(answer["name"] or "").split()) if answer["wrong"] is True else ""
    except (LLMError, json.JSONDecodeError, KeyError, TypeError) as e:
        logger.error("Could not check the name of thread %r: %s", title, e)
        return title
    return name if 0 < len(name) <= 80 else title
