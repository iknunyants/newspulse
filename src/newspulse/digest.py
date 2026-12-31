"""Turns a user's queued articles into a ranked list of stories."""
import json
import logging
from dataclasses import dataclass

from newspulse.config import settings
from newspulse.db.models import Article, Topic
from newspulse.formatting import DIGEST_TOP_STORIES
from newspulse.llm_client import LLMError, complete, parse_json

logger = logging.getLogger(__name__)


@dataclass
class DigestStory:
    articles: list[Article]  # oldest first; the first one is shown, the others are linked
    topic_texts: list[str]


def group_stories(items: list[tuple[Article, list[Topic]]]) -> list[DigestStory]:
    """Combine queued articles that report the same event."""
    stories: dict[int, DigestStory] = {}
    for article, topics in items:
        story = stories.setdefault(article.story_id or article.id, DigestStory([], []))
        story.articles.append(article)
        story.topic_texts += [
            t.topic_text for t in topics if t.topic_text not in story.topic_texts
        ]
    return list(stories.values())


async def rank_stories(stories: list[DigestStory]) -> list[DigestStory]:
    """Sort stories from most to least important.

    If the LLM can't rank them, stories covered by more sources come first.
    """
    stories = sorted(stories, key=lambda s: len({a.source for a in s.articles}), reverse=True)
    if len(stories) < 2:
        return stories
    numbered = "\n".join(
        f"{i}. {s.articles[0].event or s.articles[0].title} "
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
                model=settings.llm_model_stories,
                temperature=0,
                max_tokens=1024 + 8 * len(stories),
            )
        )
        order = [n for n in dict.fromkeys(answer) if type(n) is int and 1 <= n <= len(stories)]
    except (LLMError, json.JSONDecodeError, TypeError) as e:
        logger.error("Digest ranking failed, sorting by number of sources: %s", e)
        order = []
    order += [n for n in range(1, len(stories) + 1) if n not in order]
    return [stories[n - 1] for n in order]
