from __future__ import annotations

import re
from typing import Any

from pawgrab.engine.links import absolute_url, image_source, page_base
from pawgrab.utils.text import inline_text, parse_html

_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^"'()\s]+))\s*\)""")
_EMBED_HOSTS = ("youtube", "youtu.be", "vimeo", "dailymotion", "wistia")
_NOT_A_PAGE = ("#", "javascript:", "mailto:", "tel:", "data:")


def extract_all_media(html: str, base_url: str = "") -> dict[str, Any]:
    try:
        tree = parse_html(html)
    except Exception:
        return {"images": [], "videos": [], "audio": [], "links": []}
    base = page_base(tree, base_url)
    return {
        "images": _extract_images(tree, base),
        "videos": _extract_videos(tree, base),
        "audio": _extract_audio(tree, base),
        "links": _extract_links(tree, base),
    }


def _extract_images(tree, base_url: str) -> list[dict[str, Any]]:
    images = []
    for img in tree.iter("img"):
        src = image_source(img) or img.get("src")
        if not src:
            continue
        image = {"src": absolute_url(src, base_url), "alt": img.get("alt", ""), "title": img.get("title", "")}
        for name in ("width", "height", "srcset"):
            if img.get(name):
                image[name] = img.get(name)
        images.append(image)

    for style in tree.xpath("//@style[contains(., 'url(')]"):
        for groups in _CSS_URL.findall(style):
            if url := "".join(groups).strip():
                images.append({"src": absolute_url(url, base_url), "alt": "", "title": "", "source": "css-background"})
    return images


def _sources(player, base_url: str) -> list[dict[str, str]]:
    """Files listed by a ``<video>`` or ``<audio>``, its ``<source>`` children first."""
    listed = [(source.get("src"), source.get("type", "")) for source in player.iter("source")]
    listed.append((player.get("src"), ""))
    return [{"src": absolute_url(src, base_url), "type": kind} for src, kind in listed if src]


def _extract_videos(tree, base_url: str) -> list[dict[str, Any]]:
    videos = []
    for video in tree.iter("video"):
        if sources := _sources(video, base_url):
            videos.append(
                {
                    "sources": sources,
                    "poster": absolute_url(video.get("poster"), base_url) if video.get("poster") else None,
                    "width": video.get("width"),
                    "height": video.get("height"),
                }
            )

    for iframe in tree.iter("iframe"):
        src = iframe.get("src") or iframe.get("data-src") or ""
        if any(host in src for host in _EMBED_HOSTS):
            videos.append(
                {
                    "sources": [{"src": absolute_url(src, base_url), "type": "embed"}],
                    "width": iframe.get("width"),
                    "height": iframe.get("height"),
                    "embed": True,
                }
            )
    return videos


def _extract_audio(tree, base_url: str) -> list[dict[str, Any]]:
    return [{"sources": sources} for audio in tree.iter("audio") if (sources := _sources(audio, base_url))]


def _extract_links(tree, base_url: str) -> list[dict[str, Any]]:
    links = []
    for a in tree.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.lower().startswith(_NOT_A_PAGE):
            continue
        link = {"href": absolute_url(href, base_url), "text": inline_text(a), "title": a.get("title", "")}
        for name in ("rel", "target"):
            if a.get(name):
                link[name] = a.get(name)
        links.append(link)
    return links
