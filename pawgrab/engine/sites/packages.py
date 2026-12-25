from __future__ import annotations

import asyncio
import re
from urllib.parse import quote

from pawgrab.engine.sites.http import api_json, match_path
from pawgrab.exceptions import PawgrabError

pypi_match = match_path(r"/project/(?P<name>[\w.-]+)(?:/(?P<version>[\w.!+-]+))?", "pypi.org")
npm_match = match_path(r"/package/(?P<name>(?:@[\w.~-]+/)?[\w.~-]+)(?:/v/(?P<version>[\w.+-]+))?", "npmjs.com", "npmjs.org")
crates_match = match_path(r"/crates/(?P<name>[\w-]+)(?:/(?P<version>\d[\w.+-]*))?(?:/\w+)?", "crates.io")
docker_match = match_path(r"/(?:_/(?P<official>[\w.-]+)|r/(?P<owner>[\w-]+)/(?P<name>[\w.-]+))(?:/tags)?", "hub.docker.com")

_EMAIL_NAME = re.compile(r"\s*\"?([^<>\",]+?)\"?\s*<[^>]*>")


async def fetch_pypi(url: str, limit: int) -> dict:
    """A Python package from PyPI's JSON API."""
    target = pypi_match(url)
    version = f"/{target['version']}" if target["version"] else ""
    data = await api_json(f"https://pypi.org/pypi/{target['name']}{version}/json", missing="Package")
    info = data["info"]
    files = data.get("urls") or []
    authors = [name for field in ("author", "maintainer") if (name := info.get(field))]
    authors += [name for field in ("author_email", "maintainer_email") for name in _EMAIL_NAME.findall(info.get(field) or "")]
    return {
        "name": info["name"],
        "version": info["version"],
        "summary": info.get("summary"),
        "description": info.get("description"),
        "description_type": info.get("description_content_type"),
        "license": info.get("license_expression") or info.get("license"),
        "authors": list(dict.fromkeys(authors)),
        "keywords": [word for word in re.split(r"[,\s]+", info.get("keywords") or "") if word],
        "requires_python": info.get("requires_python"),
        "dependencies": info.get("requires_dist") or [],
        "links": info.get("project_urls") or {},
        "classifiers": info.get("classifiers") or [],
        "published_at": min((f["upload_time_iso_8601"] for f in files), default=None),
        "yanked": info.get("yanked"),
        "files": [{"name": f["filename"], "type": f["packagetype"], "size": f["size"], "url": f["url"], "sha256": f["digests"].get("sha256")} for f in files[:limit]],
        "versions": len(data["releases"]) if "releases" in data else None,
        "vulnerabilities": [
            {"id": v.get("id"), "aliases": v.get("aliases"), "fixed_in": v.get("fixed_in"), "summary": v.get("summary")} for v in data.get("vulnerabilities") or []
        ],
    }


async def _npm_downloads(name: str) -> int | None:
    try:
        return (await api_json(f"https://api.npmjs.org/downloads/point/last-week/{quote(name, safe='@/')}")).get("downloads")
    except Exception:
        return None


async def fetch_npm(url: str, limit: int) -> dict:
    """A JavaScript package from the npm registry."""
    target = npm_match(url)
    name = target["name"]
    registry = f"https://registry.npmjs.org/{quote(name, safe='@')}"
    data, tags, downloads = await asyncio.gather(
        api_json(f"{registry}/{target['version'] or 'latest'}", missing="Package"),
        api_json(f"https://registry.npmjs.org/-/package/{quote(name, safe='@')}/dist-tags", missing="Package"),
        _npm_downloads(name),
    )
    if not isinstance(data, dict) or "name" not in data:
        raise PawgrabError.not_found(url, "Package")
    repository, author, dist = data.get("repository"), data.get("author"), data.get("dist") or {}
    licence = data.get("license")
    return {
        "name": data["name"],
        "version": data.get("version"),
        "description": data.get("description"),
        "license": licence.get("type") if isinstance(licence, dict) else licence,
        "author": author.get("name") if isinstance(author, dict) else author,
        "maintainers": [m["name"] for m in data.get("maintainers") or [] if isinstance(m, dict) and m.get("name")],
        "keywords": data.get("keywords") or [],
        "homepage": data.get("homepage"),
        "repository": repository.get("url") if isinstance(repository, dict) else repository,
        "engines": data.get("engines") or {},
        "dependencies": data.get("dependencies") or {},
        "peer_dependencies": data.get("peerDependencies") or {},
        "dist_tags": tags,
        "deprecated": data.get("deprecated") or None,
        "unpacked_size": dist.get("unpackedSize"),
        "tarball": dist.get("tarball"),
        "weekly_downloads": downloads,
    }


async def fetch_crate(url: str, limit: int) -> dict:
    """A Rust crate from the crates.io API."""
    target = crates_match(url)
    data = await api_json(f"https://crates.io/api/v1/crates/{target['name']}", {"include": "default_version,keywords,categories,downloads"}, missing="Crate")
    crate, release = data["crate"], next(iter(data.get("versions") or []), {})
    if target["version"]:
        release = (await api_json(f"https://crates.io/api/v1/crates/{target['name']}/{target['version']}", missing="Crate version"))["version"]
    return {
        "name": crate["name"],
        "version": release.get("num"),
        "latest_version": crate.get("max_stable_version") or crate.get("max_version"),
        "description": crate.get("description"),
        "license": release.get("license"),
        "homepage": crate.get("homepage"),
        "documentation": crate.get("documentation"),
        "repository": crate.get("repository"),
        "keywords": crate.get("keywords") or [],
        "categories": [c["category"] for c in data.get("categories") or []],
        "downloads": crate.get("downloads"),
        "recent_downloads": crate.get("recent_downloads"),
        "version_downloads": release.get("downloads"),
        "versions": crate.get("num_versions"),
        "features": sorted(release.get("features") or {}),
        "rust_version": release.get("rust_version"),
        "crate_size": release.get("crate_size"),
        "yanked": release.get("yanked"),
        "published_at": release.get("created_at"),
        "created_at": crate.get("created_at"),
    }


async def fetch_docker(url: str, limit: int) -> dict:
    """A container image repository and its newest tags from Docker Hub."""
    target = docker_match(url)
    path = f"{target['owner'] or 'library'}/{target['name'] or target['official']}"
    base = f"https://hub.docker.com/v2/repositories/{path}"
    data, tags = await asyncio.gather(api_json(f"{base}/", missing="Image"), api_json(f"{base}/tags", {"page_size": min(limit, 100)}, missing="Image"))
    return {
        "name": path.removeprefix("library/"),
        "official": path.startswith("library/"),
        "description": data.get("description"),
        "readme": data.get("full_description"),
        "stars": data.get("star_count"),
        "pulls": data.get("pull_count"),
        "categories": [c["name"] for c in data.get("categories") or []],
        "last_updated": data.get("last_updated"),
        "created_at": data.get("date_registered"),
        "tag_count": tags.get("count"),
        "tags": [
            {
                "name": tag["name"],
                "last_updated": tag.get("last_updated"),
                "digest": tag.get("digest"),
                "size": tag.get("full_size"),
                "platforms": ["/".join(filter(None, (i.get("os"), i.get("architecture"), i.get("variant")))) for i in tag.get("images") or [] if i.get("os") != "unknown"],
            }
            for tag in tags.get("results") or []
        ],
    }
