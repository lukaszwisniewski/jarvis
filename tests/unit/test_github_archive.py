"""GitHub archive search: when it is used, its limits, its cache, its results.

A fake GitHub answers through httpx.MockTransport with real .tar.gz bytes.
No request leaves the process.
"""

import io
import logging
import tarfile
from unittest.mock import patch

import httpx
import pytest

import app.connectors.github_archive as github_archive
from app.config import settings
from app.connectors.github import GitHubConnector
from app.retrieval.providers.github_provider import GitHubProvider

REPO = "demo/one"
OTHER = "demo/two"
SHA = "a" * 40
EXTENSIONS = [".py", ".md"]
FILES = {
    "app/slack.py": "def handler():\n    # keep a slow broker off the loop\n",
    "README.md": "The slack handler.\n",
    "data.json": '{"slack": "handler broker"}',
    "other.py": "nothing relevant\n",
}

EMPTY_INCOMPLETE = {"total_count": 0, "incomplete_results": True, "items": []}
EMPTY_COMPLETE = {"total_count": 0, "incomplete_results": False, "items": []}


def api_item(path: str) -> dict:
    return {
        "path": path,
        "url": f"https://api.github.com/repos/{REPO}/contents/{path}",
        "html_url": f"https://github.com/{REPO}/blob/main/{path}",
    }


def make_archive(files: dict[str, str], extra=()) -> bytes:
    """Build an archive like GitHub's: one top folder, commit SHA in a header."""
    buffer = io.BytesIO()
    with tarfile.open(
        fileobj=buffer,
        mode="w:gz",
        format=tarfile.PAX_FORMAT,
        pax_headers={"comment": SHA},
    ) as tar:
        folder = tarfile.TarInfo("demo-one-aaaaaaa")
        folder.type = tarfile.DIRTYPE
        tar.addfile(folder)
        for path, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"demo-one-aaaaaaa/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for info, data in extra:
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class ChunkedStream(httpx.AsyncByteStream):
    """Sends 100 bytes at a time, like a real streamed download."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.sent = 0

    async def __aiter__(self):
        for start in range(0, len(self.data), 100):
            chunk = self.data[start : start + 100]
            self.sent += len(chunk)
            yield chunk


class FakeGitHub:
    def __init__(self) -> None:
        self.streams: list[ChunkedStream] = []
        self.search_replies: list[dict | int] = [EMPTY_INCOMPLETE]
        self.archives: dict[str, bytes | int] = {REPO: make_archive(FILES)}
        self.searches = 0
        self.downloads: list[str] = []
        self.download_auth: list[str | None] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "codeload.example.test":
            self.download_auth.append(request.headers.get("Authorization"))
            self.streams.append(ChunkedStream(self.archives[path.strip("/")]))
            return httpx.Response(200, stream=self.streams[-1])
        if path == "/search/code":
            # One reply per query; the last one repeats.
            reply = self.search_replies[
                min(self.searches, len(self.search_replies) - 1)
            ]
            self.searches += 1
            if isinstance(reply, int):
                return httpx.Response(reply, json={})
            return httpx.Response(200, json=reply)
        if path.endswith("/tarball"):
            repo = path.removeprefix("/repos/").removesuffix("/tarball")
            self.downloads.append(repo)
            archive = self.archives.get(repo, 404)
            if isinstance(archive, int):
                return httpx.Response(archive, json={})
            return httpx.Response(
                302, headers={"Location": f"https://codeload.example.test/{repo}"}
            )
        raise AssertionError(f"unexpected request: {path}")


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    real_client = httpx.AsyncClient

    class MockedAsyncClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(fake.handle)
            super().__init__(*args, **kwargs)

    # Set explicitly so a local .env cannot change the result.
    monkeypatch.setattr(settings, "github_search_mode", "auto")
    monkeypatch.setattr(settings, "github_token", "TOKEN-VALUE")
    monkeypatch.setattr(settings, "github_archive_max_mb", 20)
    monkeypatch.setattr(settings, "github_archive_max_extracted_mb", 100)
    github_archive._cache.clear()
    with patch.object(httpx, "AsyncClient", MockedAsyncClient):
        yield fake
    github_archive._cache.clear()


async def search(queries=("slack handler",), repos=(REPO,)) -> list[str]:
    items = await GitHubConnector().search(
        list(queries), list(repos), EXTENSIONS, {".py": 5, ".md": 2}
    )
    return [item["path"] for item in items]


def warnings(caplog) -> str:
    return "\n".join(
        r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
    )


# --- which mode is used ------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_uses_archive_when_all_searches_are_empty_and_incomplete(
    github, caplog
) -> None:
    caplog.set_level(logging.INFO)

    paths = await search(["slack", "handler"])

    assert set(paths) == {"app/slack.py", "README.md"}
    assert github.searches == 2
    assert github.downloads == [REPO]
    assert "github search used: archive (GITHUB_SEARCH_MODE=auto)" in caplog.text
    assert "may be incomplete for 2 of 2 queries" in warnings(caplog)
    # The old message would point to the wrong cause.
    assert "allowed extensions" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies",
    [
        pytest.param([EMPTY_COMPLETE], id="empty and complete"),
        pytest.param(
            [{"total_count": 1, "items": [api_item("app/a.py")]}], id="normal"
        ),
        pytest.param([EMPTY_INCOMPLETE, EMPTY_COMPLETE], id="one complete"),
        pytest.param(
            [
                EMPTY_INCOMPLETE,
                {
                    "total_count": 1,
                    "incomplete_results": True,
                    "items": [api_item("app/a.py")],
                },
            ],
            id="one with results",
        ),
        pytest.param([EMPTY_INCOMPLETE, 403], id="one failed"),
    ],
)
async def test_auto_stays_on_the_api_otherwise(github, caplog, replies) -> None:
    caplog.set_level(logging.INFO)
    github.search_replies = replies

    await search(["first", "second"])

    assert github.downloads == []
    assert "github search used: api (GITHUB_SEARCH_MODE=auto)" in caplog.text


@pytest.mark.asyncio
async def test_archive_mode_never_calls_code_search(github, monkeypatch) -> None:
    monkeypatch.setattr(settings, "github_search_mode", "archive")

    assert "app/slack.py" in await search()
    assert github.searches == 0
    assert github.downloads == [REPO]


@pytest.mark.asyncio
async def test_api_mode_never_downloads_the_archive(github, monkeypatch) -> None:
    monkeypatch.setattr(settings, "github_search_mode", "api")

    assert await search() == []
    assert github.searches == 1
    assert github.downloads == []


@pytest.mark.asyncio
async def test_extension_warning_only_when_results_were_filtered_out(
    github, caplog
) -> None:
    github.search_replies = [EMPTY_COMPLETE]
    await search()
    assert "allowed extensions" not in caplog.text

    github.searches = 0
    github.search_replies = [{"total_count": 1, "items": [api_item("data.json")]}]
    assert await search() == ["data.json"]
    assert "no github results matched allowed extensions" in caplog.text


# --- limits and bad archives -------------------------------------------------


@pytest.mark.asyncio
async def test_download_stops_at_the_compressed_limit(
    github, caplog, monkeypatch
) -> None:
    monkeypatch.setattr(github_archive, "_MB", 10)  # 20 MB becomes 200 bytes

    assert len(github.archives[REPO]) > 200
    assert await search() == []
    assert "download exceeds GITHUB_ARCHIVE_MAX_MB" in warnings(caplog)
    assert github.streams[0].sent == 300  # stopped at the first chunk over 200


@pytest.mark.asyncio
async def test_archive_bomb_stops_at_the_extracted_limit(
    github, caplog, monkeypatch
) -> None:
    # 5 MB of zeros compresses to a few kB, so only the second limit catches it.
    monkeypatch.setattr(settings, "github_archive_max_extracted_mb", 1)
    bomb = make_archive({"app/slack.py": "\0" * (5 * 1024 * 1024)})
    assert len(bomb) < 100_000
    github.archives[REPO] = bomb

    with patch.object(
        github_archive.gzip.GzipFile,
        "read",
        autospec=True,
        side_effect=github_archive.gzip.GzipFile.read,
    ) as read:
        assert await search() == []

    assert "contents exceed GITHUB_ARCHIVE_MAX_EXTRACTED_MB" in warnings(caplog)
    # It stopped early instead of unpacking everything first.
    assert sum(call.args[1] for call in read.call_args_list) < 1.1 * 1024 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "archive",
    [
        pytest.param(404, id="not found"),
        pytest.param(b"not an archive", id="not gzip"),
        pytest.param(make_archive(FILES)[:120], id="truncated"),
    ],
)
async def test_failed_or_bad_archive_is_a_warning(github, caplog, archive) -> None:
    github.archives[REPO] = archive

    assert await search() == []
    assert f"github archive search failed for {REPO}" in warnings(caplog)
    assert "codeload" not in caplog.text  # redirect URLs can carry a token
    assert github_archive._cache == {}


@pytest.mark.asyncio
async def test_unsafe_members_are_skipped(github, caplog) -> None:
    link = tarfile.TarInfo("demo-one-aaaaaaa/link.py")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    hardlink = tarfile.TarInfo("demo-one-aaaaaaa/hard.py")
    hardlink.type, hardlink.linkname = tarfile.LNKTYPE, "demo-one-aaaaaaa/x"
    fifo = tarfile.TarInfo("demo-one-aaaaaaa/fifo.py")
    fifo.type = tarfile.FIFOTYPE
    unsafe = [
        (tarfile.TarInfo("/absolute/slack.py"), b"slack handler"),
        (tarfile.TarInfo("demo-one-aaaaaaa/../../slack.py"), b"slack handler"),
        (link, b""),
        (hardlink, b""),
        (fifo, b""),
    ]
    github.archives[REPO] = make_archive({"app/ok.py": "slack handler"}, unsafe)

    assert await search() == ["app/ok.py"]
    assert "skipped 5 unsafe or non-regular members" in warnings(caplog)


# --- several repositories and the cache ---------------------------------------


@pytest.mark.asyncio
async def test_one_failed_repo_does_not_break_the_other(github, caplog) -> None:
    github.archives[OTHER] = 404

    assert "app/slack.py" in await search(repos=[OTHER, REPO])
    assert f"github archive search failed for {OTHER}" in warnings(caplog)


@pytest.mark.asyncio
async def test_cache_reuses_a_repo_until_it_expires(github, monkeypatch) -> None:
    first = await search()
    assert await search() == first
    assert github.downloads == [REPO]

    until, archive = github_archive._cache[REPO]
    github_archive._cache[REPO] = (until - github_archive.CACHE_TTL_SECONDS, archive)
    await search()
    assert github.downloads == [REPO, REPO]


@pytest.mark.asyncio
async def test_cache_is_never_shared_between_repos(github) -> None:
    github.archives[OTHER] = make_archive({"two/slack.py": "slack handler"})

    assert set(await search(repos=[REPO])) == {"app/slack.py", "README.md"}
    assert await search(repos=[OTHER]) == ["two/slack.py"]
    assert github.downloads == [REPO, OTHER]


@pytest.mark.asyncio
async def test_token_is_not_sent_to_the_redirect_host(github) -> None:
    await search()

    assert github.download_auth == [None]


# --- results -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_matches_respect_extensions_and_use_the_normal_ranking(github) -> None:
    items = await GitHubConnector().search(
        ["slack handler"], [REPO], EXTENSIONS, {".py": 5, ".md": 2}
    )

    # data.json matches the query but is not an allowed type.
    assert [(i["path"], i["_local_score"]) for i in items] == [
        ("app/slack.py", 10),  # .py (5) + "slack" in the path (5)
        ("README.md", 2),
    ]


@pytest.mark.asyncio
async def test_provider_builds_results_from_the_archive(github, monkeypatch) -> None:
    monkeypatch.setattr(settings, "github_repos", [REPO])
    monkeypatch.setattr(settings, "github_allowed_extensions", EXTENSIONS)

    # The fake GitHub fails on any contents request, so no file is fetched twice.
    results = await GitHubProvider().search(["slow broker"])

    assert [r.title for r in results] == ["app/slack.py"]
    assert "slow broker" in results[0].snippet
    assert results[0].url == f"https://github.com/{REPO}/blob/{SHA}/app/slack.py"


def test_find_matches_prefers_files_with_more_query_terms() -> None:
    archive = github_archive.Archive(
        ref="HEAD",
        files={
            "a.py": "broker broker broker",
            "b.py": "slow_broker",
            "c.py": "brokerage slowly",  # whole words only
        },
    )

    items = github_archive.find_matches(REPO, archive, ["slow broker"], (".py",))

    assert [item["path"] for item in items] == ["b.py", "a.py"]
