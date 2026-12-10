"""
FastAPI application providing a simple API for retrieving YouTube video transcripts.

Endpoints:

* ``GET /health`` - simple health check returning status.
* ``GET /extract-video-id`` - optional helper that extracts a YouTube video ID from a URL.
* ``GET /transcript`` - returns the transcript text for a given ``videoId``.

Security:

The API uses a simple API key mechanism. An API key must be provided in the
``X-API-Key`` request header. The expected key is configured via the
``API_KEY`` environment variable. If no key is configured, the API will
not enforce authentication (useful during local development).
"""

import asyncio
from dataclasses import dataclass
import math
import os
import re
import secrets
from contextlib import asynccontextmanager
from typing import Optional
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.security.api_key import APIKeyHeader
from starlette.concurrency import run_in_threadpool

from snapshots import Snapshots
from mcp_server import OAuthConfig, build_mcp
from requests import Session, HTTPError
from youtube_transcript_api import (
    CouldNotRetrieveTranscript, FetchedTranscript, FetchedTranscriptSnippet,
    NoTranscriptFound, RequestBlocked, TranscriptsDisabled,
)
from youtube_transcript_api._transcripts import TranscriptListFetcher

load_dotenv()

VIDEO_ID_PATTERN = re.compile(r"^[0-9A-Za-z_-]{11}$")

# Read API key from environment. Do not hard-code secrets in the code.
API_KEY: Optional[str] = os.getenv("API_KEY")
# Header object to extract the API key from requests. Setting ``auto_error=False``
# allows us to handle missing keys manually.
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

@asynccontextmanager
async def lifespan(app):
    if mcp is None:
        yield
    else:
        async def purge_expired():
            while True:
                await run_in_threadpool(snapshots.purge)
                await asyncio.sleep(60)

        async with mcp.session_manager.run():
            async with asyncio.TaskGroup() as tasks:
                cleanup = tasks.create_task(purge_expired())
                try:
                    yield
                finally:
                    cleanup.cancel()


app = FastAPI(title="YouTube Transcript API", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def enforce_utf8_json_charset(request: Request, call_next) -> Response:
    """Make JSON responses explicit about UTF-8 for clients that guess incorrectly."""
    response = await call_next(request)
    content_type = response.headers.get("content-type")
    if content_type and content_type.startswith("application/json") and "charset=" not in content_type:
        response.headers["content-type"] = "application/json; charset=utf-8"
    return response


def is_valid_video_id(video_id: str) -> bool:
    """Return True when the input matches the canonical YouTube video ID format."""
    return bool(VIDEO_ID_PATTERN.fullmatch(video_id))


def extract_video_id_from_url(url: str) -> Optional[str]:
    """Extract a YouTube video ID from common YouTube URL formats."""
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.strip("/")

    if host == "youtu.be":
        candidate = path.split("/", 1)[0]
        return candidate if is_valid_video_id(candidate) else None

    if host in {"youtube.com", "m.youtube.com"}:
        if path == "watch":
            candidate = parse_qs(parsed.query).get("v", [None])[0]
            return candidate if candidate and is_valid_video_id(candidate) else None

        parts = [part for part in path.split("/") if part]
        if len(parts) >= 2 and parts[0] in {"embed", "shorts", "live", "v"}:
            candidate = parts[1]
            return candidate if is_valid_video_id(candidate) else None

    return None


def language_tag(value):
    """Normalize usable YouTube language tags, excluding undefined/multilingual tags."""
    if not isinstance(value, str):
        return ""
    tag = value.strip().replace("_", "-").lower()
    if tag.split("-")[0] in {"und", "mul", "zxx"}:
        return ""
    return tag if re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{1,8})*", tag) else ""


def player_audio_language(player):
    details = player.get("videoDetails") or {}
    microformat = (player.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    for info in (details, microformat):
        tag = language_tag(info.get("defaultAudioLanguage"))
        if tag:
            return tag

    original = set()
    for fmt in (player.get("streamingData") or {}).get("adaptiveFormats", []):
        audio = fmt.get("audioTrack") or {}
        # The default playback track may be a localized dub. Use only a track
        # explicitly marked as original. The player request uses English labels.
        if audio.get("audioIsOriginal") or re.search(r"\boriginal\b", audio.get("displayName", ""), re.I):
            tag = language_tag(audio.get("id", "").split(".")[0])
            if tag:
                original.add(tag)
    return next(iter(original)) if len(original) == 1 else ""


class PlayerBotChallenge(RequestBlocked):
    """The player explicitly requested anti-bot verification."""


class LanguageAwareFetcher(TranscriptListFetcher):
    """Read audio metadata from the player response containing the captions."""

    audio_language = ""

    def _assert_playability(self, playability_status_data, video_id):
        try:
            super()._assert_playability(playability_status_data, video_id)
        except RequestBlocked as exc:
            if playability_status_data.get("status") == "LOGIN_REQUIRED" and type(exc) is RequestBlocked:
                raise PlayerBotChallenge(video_id) from exc
            raise

    def _extract_captions_json(self, innertube_data, video_id):
        captions = super()._extract_captions_json(innertube_data, video_id)
        self.audio_language = player_audio_language(innertube_data)
        return captions


def select_track(video_id, transcript_list, audio_language, languages):
    tracks = list(transcript_list)
    if not tracks:
        raise TranscriptsDisabled(video_id)
    if not audio_language:
        # A unique ASR language is evidence about speech. Manual captions alone
        # may be translations, and multiple ASR languages may represent dubs.
        detected = {language_tag(t.language_code) for t in tracks if t.is_generated}
        detected.discard("")
        if len(detected) == 1:
            audio_language = detected.pop()

    choices = [*(languages or []), audio_language, "pl"]
    for code in map(language_tag, choices):
        if not code:
            continue
        base = code.split("-")[0]
        matches = [t for t in tracks if language_tag(t.language_code).split("-")[0] == base]
        if matches:
            return min(matches, key=lambda t: (
                language_tag(t.language_code) != code, t.is_generated,
                language_tag(t.language_code) != base, t.language_code,
            ))
    raise NoTranscriptFound(video_id, [c for c in choices if c], transcript_list)


@dataclass
class ProviderTrack:
    language_code: str
    is_generated: bool


class ProviderTranscript(FetchedTranscript):
    """Existing captions retrieved from FreeTranscriptAPI."""


def provider_json(session, endpoint, params):
    response = session.get(f"https://api.freetranscriptapi.com/v1/{endpoint}",
                           params=params, timeout=(5, 25), allow_redirects=False)
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError("Unexpected provider response")
    return response.json()


def fetch_provider_transcript(video_id, languages, audio_language):
    with Session() as session:
        params = {"video_url": video_id}
        listing = provider_json(session, "languages", params)
        tracks = [ProviderTrack(row["code"], row["auto_generated"]) for row in listing["languages"]
                  if language_tag(row.get("code")) and isinstance(row.get("auto_generated"), bool)]
        track = select_track(video_id, tracks, audio_language, languages)
        payload = provider_json(session, "transcript", {**params, "lang": track.language_code})
    if language_tag(payload.get("language")) != language_tag(track.language_code):
        raise NoTranscriptFound(video_id, [track.language_code], tracks)
    snippets = []
    for row in payload["transcript"]:
        text, start, duration = row["text"], row["start"], row["duration"]
        if not isinstance(text, str) or not text.strip() or not all(
            type(n) in (float, int) and math.isfinite(n) and n >= 0 for n in (start, duration)
        ):
            raise ValueError("Invalid caption segment")
        snippets.append(FetchedTranscriptSnippet(text, start, duration))
    if not snippets:
        raise TranscriptsDisabled(video_id)
    return ProviderTranscript(snippets, video_id, track.language_code, track.language_code, track.is_generated)


def fetch_best_transcript(video_id: str, languages=None):
    with Session() as session:
        session.headers.update({"Accept-Language": "en-US"})
        fetcher = LanguageAwareFetcher(session, None)
        try:
            tracks = fetcher.fetch(video_id)
        except PlayerBotChallenge:
            if os.getenv("TRANSCRIPT_FALLBACK_ENABLED", "true").lower() != "true":
                raise
            return fetch_provider_transcript(video_id, languages, fetcher.audio_language)
        return select_track(video_id, tracks, fetcher.audio_language, languages).fetch()


def serialize_transcript(video_id: str, transcript) -> dict:
    """Convert a fetched transcript object into the public API response shape."""
    transcript_items = transcript.to_raw_data()
    response = {
        "videoId": video_id,
        "text": " ".join(entry.get("text", "") for entry in transcript_items),
        "source": "freetranscriptapi" if isinstance(transcript, ProviderTranscript) else "youtube_transcript_api",
    }
    if transcript.language:
        response["language"] = transcript.language
    return response


async def verify_api_key(provided_key: Optional[str] = Depends(api_key_header)) -> None:
    """Dependency that verifies the provided API key."""
    if API_KEY and (not provided_key or not secrets.compare_digest(provided_key.encode(), API_KEY.encode())):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


@app.get("/health", tags=["Utility"], summary="Service health check")
async def health() -> dict:
    """Return a simple JSON response indicating the service is running."""
    return {"status": "ok"}


@app.get(
    "/extract-video-id",
    tags=["Utility"],
    summary="Extract a YouTube video ID from a URL",
    responses={
        200: {"description": "Extracted video ID", "content": {"application/json": {"example": {"videoId": "dQw4w9WgXcQ"}}}},
        400: {"description": "Invalid YouTube URL"},
    },
)
async def extract_video_id(url: str, _: None = Depends(verify_api_key)) -> dict:
    """Extract the 11-character YouTube video ID from a full YouTube URL."""
    video_id = extract_video_id_from_url(url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Invalid YouTube URL")
    return {"videoId": video_id}


@app.get(
    "/transcript",
    tags=["Transcript"],
    summary="Fetch the transcript for a YouTube video",
    responses={
        200: {
            "description": "Transcript found",
            "content": {
                "application/json": {
                    "example": {
                        "videoId": "dQw4w9WgXcQ",
                        "text": "Never gonna give you up, never gonna let you down...",
                        "language": "en",
                        "source": "youtube_transcript_api",
                    }
                }
            },
        },
        400: {"description": "Invalid YouTube video ID"},
        404: {"description": "Transcript not available"},
        500: {"description": "Unexpected error"},
    },
)
async def get_transcript(videoId: str, _: None = Depends(verify_api_key)) -> dict:
    """Retrieve the transcript text for the specified YouTube video ID."""
    return await run_in_threadpool(retrieve_transcript, videoId)


@app.get(
    "/transcript-from-url",
    tags=["Transcript"],
    summary="Fetch the transcript for a YouTube URL",
    responses={
        200: {
            "description": "Transcript found",
            "content": {
                "application/json": {
                    "example": {
                        "videoId": "dQw4w9WgXcQ",
                        "text": "Never gonna give you up, never gonna let you down...",
                        "language": "en",
                        "source": "youtube_transcript_api",
                    }
                }
            },
        },
        400: {"description": "Invalid YouTube URL"},
        404: {"description": "Transcript not available"},
        500: {"description": "Unexpected error"},
    },
)
async def get_transcript_from_url(url: str, _: None = Depends(verify_api_key)) -> dict:
    """Retrieve the transcript text for the specified YouTube URL."""
    video_id = extract_video_id_from_url(url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Invalid YouTube URL")

    return await run_in_threadpool(retrieve_transcript, video_id)


def retrieve_transcript(video_id: str) -> dict:
    """Shared synchronous service used by REST and MCP transports."""
    if not is_valid_video_id(video_id):
        raise HTTPException(status_code=400, detail="Invalid YouTube video ID")

    try:
        transcript = fetch_best_transcript(video_id)
        return serialize_transcript(video_id, transcript)
    except CouldNotRetrieveTranscript:
        raise HTTPException(status_code=404, detail="Transcript not available for this video")
    except HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 429:
            raise HTTPException(status_code=429, detail="Transcript provider rate limit reached") from None
        raise HTTPException(status_code=502, detail="Transcript provider unavailable") from None
    except Exception:
        raise HTTPException(status_code=500, detail="Unexpected error retrieving transcript")


# Mount last so REST routes and OpenAPI keep their existing paths. Mounting at
# root also preserves the SDK's /.well-known/oauth-protected-resource/mcp route.
mcp = None
if os.getenv("MCP_ENABLED", "false").lower() == "true":
    snapshots = Snapshots(os.environ.get('TRANSCRIPT_DB', 'transcripts.sqlite3'))
    mcp = build_mcp(OAuthConfig.from_env(), lambda video, langs: fetch_best_transcript(video, langs), extract_video_id_from_url, snapshots)
    app.mount("/", mcp.streamable_http_app())
