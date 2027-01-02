"""Turns a user's queued articles into stories and threads, ranked and summarised."""
import json
import logging
from dataclasses import dataclass

from newspulse.config import settings
from newspulse.db.models import Article, Topic
from newspulse.formatting import DIGEST_TOP_STORIES, THREAD_HEADLINES
from newspulse.llm_client import TRUST_THE_TEXT, LLMError, complete, parse_json

logger = logging.getLogger(__name__)

# A digest shows this many stories of one thread as a single entry
DIGEST_THREAD_STORIES = 3


@dataclass
class DigestStory:
    articles: list[Article]  # oldest first; the first one is shown, the others are linked
    topic_texts: list[str]
    told: bool = False  # the user already got another article about it

    @property
    def label(self) -> str:
        return self.articles[0].event or self.articles[0].title


@dataclass
class DigestThread:
    """Several stories about one ongoing event, shown together."""

    thread_id: int
    title: str
    stories: list[DigestStory]
    overview: str = ""

    @property
    def articles(self) -> list[Article]:
        return [a for s in self.stories for a in s.articles]

    @property
    def topic_texts(self) -> list[str]:
        return list(dict.fromkeys(t for s in self.stories for t in s.topic_texts))

    @property
    def told(self) -> bool:
        return all(s.told for s in self.stories)

    @property
    def label(self) -> str:
        return f"{self.title} (thread of {len(self.stories)} stories)"


DigestEntry = DigestStory | DigestThread


def group_stories(
    items: list[tuple[Article, list[Topic]]], told: set[int] = frozenset()
) -> list[DigestStory]:
    """Combine queued articles that report the same event.

    told are the stories the user already got another article about.
    """
    stories: dict[int, DigestStory] = {}
    for article, topics in items:
        story_id = article.story_id or article.id
        story = stories.setdefault(story_id, DigestStory([], [], story_id in told))
        story.articles.append(article)
        story.topic_texts += [
            t.topic_text for t in topics if t.topic_text not in story.topic_texts
        ]
    return list(stories.values())


def group_threads(stories: list[DigestStory], titles: dict[int, str]) -> list[DigestEntry]:
    """Combine stories of the same thread if there are enough of them."""
    by_thread: dict[int, list[DigestStory]] = {}
    for story in stories:
        if (thread_id := story.articles[0].thread_id) in titles:
            by_thread.setdefault(thread_id, []).append(story)
    entries: list[DigestEntry] = []
    for story in stories:
        siblings = by_thread.get(story.articles[0].thread_id, [])
        if len(siblings) < DIGEST_THREAD_STORIES:
            entries.append(story)
        elif story is siblings[0]:
            thread_id = story.articles[0].thread_id
            entries.append(DigestThread(thread_id, titles[thread_id], siblings))
    return entries


async def summarise_thread(thread: DigestThread, language: str) -> None:
    """Write the thread's overview and put its most important stories first.

    If the LLM can't, there is no overview and stories with more sources come first.
    Stories the user already got another article about always come last.
    """
    some_told = any(s.told for s in thread.stories) and not thread.told
    numbered = "\n".join(
        f"{i}. {s.label}{' [known]' if some_told and s.told else ''}"
        for i, s in enumerate(thread.stories, 1)
    )
    known_rule = "Leave out the [known] ones, which the reader has read. " if some_told else ""
    prompt = (
        f"A reader follows the event \"{thread.title}\". These are the new stories about it "
        f"since the last update, oldest first:\n{numbered}\n\n"
        "Return ONLY a JSON object with these keys:\n"
        f'"overview": what changed, in {language}, in 2 to 5 short sentences with the most '
        f"important first. Use only facts from the stories. {TRUST_THE_TEXT} "
        "Say who claims something if it isn't confirmed, and say so if stories contradict each "
        f"other. {known_rule}"
        "No introduction.\n"
        f'"top": a JSON array with the numbers of the {THREAD_HEADLINES} stories that matter '
        "most, the most important first. Don't pick two about the same thing."
    )
    try:
        answer = parse_json(
            await complete(
                prompt, purpose="overview", model=settings.llm_model_stories, temperature=0,
                max_tokens=1500,
            )
        )
        overview = " ".join(str(answer["overview"] or "").split())
        top = [
            n for n in dict.fromkeys(answer["top"])
            if type(n) is int and 1 <= n <= len(thread.stories)
        ]
    except (LLMError, json.JSONDecodeError, KeyError, TypeError) as e:
        logger.error("No overview for thread %r: %s", thread.title, e)
        overview, top = "", []
    rest = [n for n in range(1, len(thread.stories) + 1) if n not in top]
    rest.sort(key=lambda n: len({a.source for a in thread.stories[n - 1].articles}), reverse=True)
    thread.overview = overview
    thread.stories = sorted((thread.stories[n - 1] for n in top + rest), key=lambda s: s.told)


async def rank_stories(stories: list[DigestEntry]) -> list[DigestEntry]:
    """Sort stories from most to least important.

    If the LLM can't rank them, stories covered by more sources come first. Stories the
    user already got another article about come last.
    """
    stories = sorted(stories, key=lambda s: len({a.source for a in s.articles}), reverse=True)
    if len(stories) < 2:
        return stories
    numbered = "\n".join(
        f"{i}. {s.label} "
        f"[topics: {', '.join(s.topic_texts)}; articles: {len(s.articles)}]"
        for i, s in enumerate(stories, 1)
    )
    prompt = (
        "You edit a reader's daily news digest. These are today's stories, each with the "
        "reader's topics it matches and the number of articles about it:\n"
        f"{numbered}\n\n"
        f"The first {DIGEST_TOP_STORIES} get a summary, the rest only a headline. Sort them "
        "from most to least important for this reader:\n"
        "- Major decisions and events with wide consequences come first, if they are "
        "squarely about a topic.\n"
        "- The top should give an overview of all the reader's topics. Lead with the main "
        "story of each subject, and place further stories about the same conflict or person "
        "lower.\n"
        "- Last come routine statements, greetings, promotions, ceremonies, year-end reviews, "
        "stories only loosely related to a topic, and news overtaken by a later story.\n\n"
        "Return ONLY a JSON array with all the story numbers in that order."
    )
    try:
        answer = parse_json(
            await complete(
                prompt,
                purpose="digest ranking",
                model=settings.llm_model_fallback,  # a long list
                temperature=0,
                max_tokens=1024 + 8 * len(stories),
            )
        )
        order = [n for n in dict.fromkeys(answer) if type(n) is int and 1 <= n <= len(stories)]
    except (LLMError, json.JSONDecodeError, TypeError) as e:
        logger.error("Digest ranking failed, sorting by number of sources: %s", e)
        order = []
    order += [n for n in range(1, len(stories) + 1) if n not in order]
    return sorted((stories[n - 1] for n in order), key=lambda s: s.told)
