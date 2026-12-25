from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import NamedTuple
from urllib.parse import urlsplit

from pawgrab.engine.feed import fetch_feed
from pawgrab.engine.github import fetch_repo, parse_repo
from pawgrab.engine.platform import _is_feed, _is_youtube_video
from pawgrab.engine.reddit import fetch_reddit, is_reddit
from pawgrab.engine.sites import apps, packages, reference, social
from pawgrab.engine.transcript import fetch_transcript


class SiteParser(NamedTuple):
    name: str
    description: str
    example: str
    match: Callable[[str], object]
    fetch: Callable[[str, int], Awaitable[dict]]
    match_named: Callable[[str], object] | None = None

    def accepts(self, url: str) -> bool:
        """Whether the parser can read a URL when it is asked for by name."""
        return bool((self.match_named or self.match)(url))


def _is_feed_file(url: str) -> bool:
    """Whether a URL names a feed of a site that also has a parser of its own."""
    return urlsplit(url).path.lower().endswith((".atom", ".rss"))


PARSERS = (
    SiteParser(
        "appstore_reviews",
        "Newest App Store reviews in the URL's country, up to 500",
        "https://apps.apple.com/us/app/wikipedia/id324715238?see-all=reviews",
        apps.appstore_reviews_match,
        apps.fetch_appstore_reviews,
        apps.appstore_match,
    ),
    SiteParser(
        "appstore_app", "App Store app: price, rating, version, screenshots", "https://apps.apple.com/us/app/wikipedia/id324715238", apps.appstore_match, apps.fetch_appstore_app
    ),
    SiteParser(
        "google_play_app",
        "Google Play app: rating, downloads, price, screenshots",
        "https://play.google.com/store/apps/details?id=org.wikipedia",
        apps.play_match,
        apps.fetch_play_app,
    ),
    SiteParser("hackernews_item", "Hacker News story or comment with its comment tree", "https://news.ycombinator.com/item?id=8863", social.hn_item_match, social.fetch_hn_item),
    SiteParser(
        "hackernews_list",
        "Hacker News front page, newest, best, ask, show or jobs, up to 100 items",
        "https://news.ycombinator.com/show",
        social.hn_list_match,
        social.fetch_hn_list,
    ),
    SiteParser("pypi_package", "Python package metadata, files and known vulnerabilities", "https://pypi.org/project/requests/", packages.pypi_match, packages.fetch_pypi),
    SiteParser("npm_package", "npm package metadata, dependencies and weekly downloads", "https://www.npmjs.com/package/express", packages.npm_match, packages.fetch_npm),
    SiteParser("crate", "Rust crate metadata, features and downloads", "https://crates.io/crates/serde", packages.crates_match, packages.fetch_crate),
    SiteParser("docker_image", "Docker Hub image: readme, pulls, stars and newest tags", "https://hub.docker.com/_/redis", packages.docker_match, packages.fetch_docker),
    SiteParser(
        "wikipedia_article",
        "Wikipedia article text by section, with image, coordinates and categories",
        "https://en.wikipedia.org/wiki/Web_scraping",
        reference.wikipedia_match,
        reference.fetch_wikipedia,
    ),
    SiteParser(
        "stackexchange_question",
        "Question on any Stack Exchange site with its answers by votes",
        "https://stackoverflow.com/questions/11227809",
        reference.stack_match,
        reference.fetch_stack_question,
    ),
    SiteParser("arxiv_paper", "arXiv paper: title, authors, abstract, categories, DOI", "https://arxiv.org/abs/1706.03762", reference.arxiv_match, reference.fetch_arxiv),
    SiteParser(
        "openstreetmap_place",
        "OpenStreetMap object or place search: address, coordinates, tags",
        "https://www.openstreetmap.org/way/5013364",
        reference.place_match,
        reference.fetch_place,
    ),
    SiteParser("bluesky_post", "Bluesky post with its replies", "https://bsky.app/profile/bsky.app/post/3l6oveex3ii2l", social.bluesky_post_match, social.fetch_bluesky_post),
    SiteParser("bluesky_profile", "Bluesky profile with its newest posts", "https://bsky.app/profile/bsky.app", social.bluesky_profile_match, social.fetch_bluesky_profile),
    SiteParser(
        "github_repo", "GitHub repository metadata", "https://github.com/psf/requests", lambda url: not _is_feed_file(url) and parse_repo(url), lambda url, limit: fetch_repo(url)
    ),
    SiteParser(
        "reddit",
        "Reddit post with comments, or a listing of posts",
        "https://www.reddit.com/r/python/",
        lambda url: not _is_feed_file(url) and is_reddit(url),
        lambda url, limit: fetch_reddit(url, limit=min(limit, 100)),
    ),
    SiteParser(
        "youtube_transcript", "Timestamped captions of a YouTube video", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", _is_youtube_video, lambda url, limit: fetch_transcript(url)
    ),
    SiteParser("mastodon_post", "Public Mastodon post on any server, with its replies", "https://mastodon.social/@Gargron/1", social.mastodon_match, social.fetch_mastodon_post),
    SiteParser("feed", "RSS or Atom feed items", "https://github.blog/feed/", _is_feed, lambda url, limit: fetch_feed(url, limit=limit)),
)


def find_parser(url: str) -> SiteParser | None:
    """The first registered parser that handles a URL."""
    return next((parser for parser in PARSERS if parser.match(url)), None)
