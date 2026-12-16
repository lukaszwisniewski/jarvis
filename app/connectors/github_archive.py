"""Search a GitHub repository's contents from its archive.

Used when GitHub code search cannot see a repository (for example, because it
is not indexed). The default branch is downloaded as one .tar.gz, read in
memory and searched locally. Nothing is written to disk.

Matches are returned in the shape of code search items, so the connector ranks
both kinds the same way.
"""

import asyncio
import gzip
import io
import logging
import re
import tarfile
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

from app.config import settings
from app.connectors.http_retry import DEFAULT_TIMEOUT, request_with_retry

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
CACHE_TTL_SECONDS = 600
DOWNLOAD_TIMEOUT_SECONDS = 60
MATCHES_PER_QUERY = 15  # same as per_page in the code search request
_MB = 1024 * 1024


class ArchiveError(Exception):
    """An archive that cannot be used. The message is safe to log."""


@dataclass(frozen=True)
class Archive:
    ref: str  # commit SHA, or "HEAD" if the archive does not name one
    files: dict[str, str]  # path -> text


# Per process. The archive endpoint is always called without a ref, so each
# entry is the default branch of exactly one repository.
_cache: dict[str, tuple[float, Archive]] = {}


async def search_archives(
    queries: list[str],
    repos: list[str],
    allowed_extensions: tuple[str, ...],
    token: str,
) -> list[dict]:
    """Search every repo; one that fails is logged and contributes nothing."""
    if not repos:
        logger.warning("github archive search needs at least one configured repo")
        return []
    per_repo = await asyncio.gather(
        *(_search_repo(repo, queries, allowed_extensions, token) for repo in repos)
    )
    return [item for items in per_repo for item in items]


async def _search_repo(
    repo: str, queries: list[str], allowed_extensions: tuple[str, ...], token: str
) -> list[dict]:
    try:
        archive = await _get_archive(repo, token)
        return await asyncio.to_thread(
            find_matches, repo, archive, queries, allowed_extensions
        )
    except Exception as exc:
        # Only our own messages are logged: an httpx error can contain the
        # redirect URL, which carries a temporary token for private repos.
        reason = str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__
        logger.warning("github archive search failed for %s: %s", repo, reason)
        return []


async def _get_archive(repo: str, token: str) -> Archive:
    key = repo.lower()
    now = time.monotonic()
    for expired in [k for k, (until, _) in _cache.items() if until <= now]:
        del _cache[expired]
    if key in _cache:
        return _cache[key][1]

    async with asyncio.timeout(DOWNLOAD_TIMEOUT_SECONDS):
        data = await _download(repo, token, settings.github_archive_max_mb * _MB)
    archive = await asyncio.to_thread(
        read_archive, repo, data, settings.github_archive_max_extracted_mb * _MB
    )
    _cache[key] = (time.monotonic() + CACHE_TTL_SECONDS, archive)
    return archive


async def _download(repo: str, token: str, max_bytes: int) -> bytes:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "identity",
    }
    # GitHub redirects to another host; httpx drops the Authorization header.
    async with httpx.AsyncClient(
        timeout=DEFAULT_TIMEOUT, follow_redirects=True
    ) as client:

        async def _fetch() -> httpx.Response:
            request = client.build_request(
                "GET", f"{GITHUB_API}/repos/{repo}/tarball", headers=headers
            )
            return await client.send(request, stream=True)

        response = await request_with_retry(_fetch, source="github")
        try:
            data = bytearray()
            # aiter_raw never decompresses, so this counts compressed bytes.
            async for chunk in response.aiter_raw():
                data += chunk
                if len(data) > max_bytes:
                    raise ArchiveError("download exceeds GITHUB_ARCHIVE_MAX_MB")
            return bytes(data)
        finally:
            await response.aclose()


class _LimitedReader:
    """Stops decompression as soon as the limit is passed (archive bombs).

    Counts everything that is decompressed, including tar headers and members
    that are skipped.
    """

    def __init__(self, raw: gzip.GzipFile, max_bytes: int) -> None:
        self._raw = raw
        self._remaining = max_bytes

    def read(self, size: int) -> bytes:
        data = self._raw.read(size)
        self._remaining -= len(data)
        if self._remaining < 0:
            raise ArchiveError("contents exceed GITHUB_ARCHIVE_MAX_EXTRACTED_MB")
        return data


def _safe_path(member: tarfile.TarInfo) -> str | None:
    """Path inside the repo, or None for a member that must not be read."""
    # A sparse file can claim a huge size that is not in the archive itself.
    if not member.isreg() or member.issparse():
        return None
    path = PurePosixPath(member.name)
    if path.is_absolute() or ".." in path.parts or "\\" in member.name:
        return None
    # GitHub puts everything in one top-level folder: owner-repo-sha/
    return "/".join(path.parts[1:]) or None


def read_archive(repo: str, data: bytes, max_bytes: int) -> Archive:
    """Read the text files of a .tar.gz into memory."""
    files: dict[str, str] = {}
    skipped = 0
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as raw:
        # "r|" reads strictly forward, so members never need a second pass.
        with tarfile.open(fileobj=_LimitedReader(raw, max_bytes), mode="r|") as tar:
            for member in tar:
                if member.isdir():
                    continue
                path = _safe_path(member)
                if path is None:
                    skipped += 1
                    continue
                content = tar.extractfile(member).read()
                try:
                    files[path] = content.decode("utf-8")
                except UnicodeDecodeError:
                    continue  # binary file
            # `git archive` stores the commit SHA as the global pax comment.
            ref = tar.pax_headers.get("comment", "HEAD")
    if skipped:
        logger.warning(
            "github archive for %s: skipped %s unsafe or non-regular members",
            repo,
            skipped,
        )
    return Archive(ref=ref, files=files)


def query_terms(query: str) -> list[str]:
    words = re.findall(r"[a-z0-9_]+", query.lower())
    return list(dict.fromkeys(word for word in words if len(word) > 2))


def find_matches(
    repo: str,
    archive: Archive,
    queries: list[str],
    allowed_extensions: tuple[str, ...],
) -> list[dict]:
    """Return code-search-like items: up to 15 files per query, best first.

    A file matches when it contains at least one query term as a whole word
    ("_" separates words). Files with more distinct terms come first, then
    files with more occurrences. This only picks candidates, like the search
    API does; the final ranking is the connector's.
    """
    files = {
        path: text.lower()
        for path, text in archive.files.items()
        if not allowed_extensions or path.lower().endswith(allowed_extensions)
    }
    items: list[dict] = []
    for query in queries:
        patterns = {
            term: re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])")
            for term in query_terms(query)
        }
        scored = []
        for path, text in files.items():
            counts = [
                len(pattern.findall(text))
                for term, pattern in patterns.items()
                if term in text  # cheap check before the regex
            ]
            distinct = sum(1 for count in counts if count)
            if distinct:
                scored.append((-distinct, -sum(counts), path))
        for _, _, path in sorted(scored)[:MATCHES_PER_QUERY]:
            quoted = quote(path)
            items.append(
                {
                    "path": path,
                    "url": f"{GITHUB_API}/repos/{repo}/contents/{quoted}",
                    "html_url": f"https://github.com/{repo}/blob/{archive.ref}/{quoted}",
                    "content": archive.files[path],
                }
            )
    return items
