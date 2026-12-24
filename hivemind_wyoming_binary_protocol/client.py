"""Synchronous Wyoming ASR/TTS helpers.

Each helper opens a short-lived connection in :func:`asyncio.run`, so it needs
a thread that runs no event loop.

A Wyoming server speaks a small event protocol over a socket:

  ASR: ``Transcribe`` (optional) → ``AudioStart`` → ``AudioChunk``* →
       ``AudioStop`` → read events until ``Transcript`` (``.text``).
  TTS: ``Synthesize`` → read ``AudioStart`` then ``AudioChunk``* until
       ``AudioStop``, concatenating the chunk audio.
"""
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from ovos_utils.log import LOG
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncClient
from wyoming.error import Error
from wyoming.event import Event
from wyoming.tts import Synthesize, SynthesizeVoice


# Seconds for one request, from the connection to the last event. A large model
# on a small computer needs many seconds for a long utterance.
DEFAULT_TIMEOUT = 60
CLOSE_TIMEOUT = 1

T = TypeVar("T")


@dataclass
class WyomingAudio:
    """Raw PCM returned by a Wyoming TTS server, with its stated format."""
    audio: bytes
    rate: int
    width: int
    channels: int


def _chunked(data: bytes, size: int):
    for i in range(0, len(data), size):
        yield data[i:i + size]


async def _request(uri: str, exchange: Callable[[AsyncClient], Awaitable[T]],
                   timeout: float) -> T:
    """Connect to ``uri`` and run ``exchange``, all in ``timeout`` seconds."""
    client = AsyncClient.from_uri(uri)

    async def connect_and_exchange() -> T:
        await client.connect()
        return await exchange(client)

    try:
        return await asyncio.wait_for(connect_and_exchange(), timeout)
    except asyncio.TimeoutError:
        raise TimeoutError(f"no answer in {timeout} seconds") from None
    finally:
        try:
            # the close waits for unsent audio, which a stuck server never reads
            await asyncio.wait_for(client.disconnect(), CLOSE_TIMEOUT)
        except (OSError, asyncio.TimeoutError) as e:
            LOG.debug(f"Wyoming connection to {uri} did not close cleanly: {e!r}")


async def _read_event(client: AsyncClient) -> Event | None:
    """Read one event. An Error event raises: some servers send nothing after it."""
    event = await client.read_event()
    if event is not None and Error.is_type(event.type):
        raise RuntimeError(Error.from_event(event).text)
    return event


async def _async_transcribe(client: AsyncClient, pcm: bytes, rate: int, width: int,
                            channels: int, lang: str | None,
                            chunk_size: int) -> str | None:
    # Transcribe primes the server (and picks the language) before audio.
    await client.write_event(Transcribe(language=lang).event())
    await client.write_event(
        AudioStart(rate=rate, width=width, channels=channels).event())
    for chunk in _chunked(pcm, chunk_size):
        await client.write_event(
            AudioChunk(rate=rate, width=width, channels=channels,
                       audio=chunk).event())
    await client.write_event(AudioStop().event())

    while True:
        event = await _read_event(client)
        if event is None:  # server closed without a Transcript
            return None
        if Transcript.is_type(event.type):
            return Transcript.from_event(event).text


async def _async_synthesize(client: AsyncClient, text: str,
                            voice: SynthesizeVoice | None) -> WyomingAudio | None:
    await client.write_event(Synthesize(text=text, voice=voice).event())

    audio = bytearray()
    rate = width = channels = None
    while True:
        event = await _read_event(client)
        if event is None:
            break
        if AudioStart.is_type(event.type):
            start = AudioStart.from_event(event)
            rate, width, channels = start.rate, start.width, start.channels
        elif AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            audio.extend(chunk.audio)
            if rate is None:  # some servers omit AudioStart
                rate, width, channels = chunk.rate, chunk.width, chunk.channels
        elif AudioStop.is_type(event.type):
            break

    if not audio or rate is None:
        return None
    return WyomingAudio(bytes(audio), rate, width, channels)


def wyoming_transcribe(uri: str, pcm: bytes, rate: int, width: int,
                       channels: int = 1, lang: str | None = None,
                       chunk_size: int = 4096,
                       timeout: float = DEFAULT_TIMEOUT) -> str | None:
    """Transcribe raw PCM via a Wyoming ASR server.

    Returns the transcript text, or ``None`` when the server produced no
    Transcript, or the request failed or timed out. Errors are logged, never
    raised.
    """
    if not pcm:
        LOG.warning("Empty audio buffer, skipping Wyoming ASR request")
        return None
    try:
        return asyncio.run(_request(
            uri,
            lambda client: _async_transcribe(client, pcm, rate, width, channels,
                                             lang, chunk_size),
            timeout))
    except Exception as e:  # noqa: BLE001 - the docstring above is the contract
        LOG.error(f"Wyoming ASR request to {uri} failed: {e}")
        return None


def wyoming_synthesize(uri: str, text: str, voice: str | None = None,
                       lang: str | None = None,
                       timeout: float = DEFAULT_TIMEOUT) -> WyomingAudio | None:
    """Synthesize ``text`` via a Wyoming TTS server.

    ``lang`` selects the voice of the server when ``voice`` is not given.

    Returns a :class:`WyomingAudio` (raw PCM + format), or ``None`` when the
    server returned no audio, or the request failed or timed out.
    """
    if not text:
        return None
    synth_voice = None
    if voice:
        synth_voice = SynthesizeVoice(name=voice)
    elif lang:
        synth_voice = SynthesizeVoice(language=lang)
    try:
        return asyncio.run(_request(
            uri, lambda client: _async_synthesize(client, text, synth_voice), timeout))
    except Exception as e:  # noqa: BLE001 - the docstring above is the contract
        LOG.error(f"Wyoming TTS request to {uri} failed: {e}")
        return None
