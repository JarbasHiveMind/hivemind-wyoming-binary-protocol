# Audio Flow
<!-- agent-hint
covers: the audio modes, the segmentation and the Wyoming exchange
source: hivemind_wyoming_binary_protocol/protocol.py, client.py
generated: no
verify: grep -q 'SILENCE_FLUSH_MS = 800' hivemind_wyoming_binary_protocol/protocol.py && grep -v '^verify:' docs/audio_flow.md | grep -q '800 ms'
see: configuration.md
-->

The plugin implements `BinaryDataHandlerProtocol` from `hivemind-plugin-manager`.
When a satellite sends a binary frame, `hivemind-core` dispatches it here based on
the `HiveMindBinaryPayloadType` tag. The speech backend is a pair of
[Wyoming](https://github.com/rhasspy/wyoming) servers reached over TCP.

## Inbound binary types

| Type | Handler | Description |
|---|---|---|
| Microphone audio chunks | `handle_microphone_input()` | Continuous raw PCM. Buffered and segmented, then transcribed. |
| STT transcription request | `handle_stt_transcribe_request()` | One-shot. Returns `recognizer_loop:transcribe.response`. |
| STT handle request | `handle_stt_handle_request()` | One-shot. Injects `recognizer_loop:utterance` into the agent. |

## Outbound flows (triggered by agent bus events)

| Bus event | Handler | Description |
|---|---|---|
| `speak:synth` | `handle_speak_synth()` | Synthesize TTS. Send a binary WAV frame to the satellite. |
| `speak:b64_audio` | `handle_speak_b64()` | Synthesize TTS. Send base64 WAV as a bus message. |
| `recognizer_loop:b64_audio` | `handle_audio_b64()` | Transcribe base64 audio. Emit an utterance on the agent bus. Without a transcript, answer the satellite. |
| `recognizer_loop:b64_transcribe` | `handle_transcribe_b64()` | Transcribe base64 audio. Reply with the transcript. |

## Microphone stream

```
satellite mic → RAW_AUDIO frames → hivemind-core
                                     │
                                     └─ per-peer buffer + silence segmentation
                                           │
                                           └─ Wyoming ASR server (Transcript)
                                                 │
                                                 └─ recognizer_loop:utterance
                                                       └─ injected into the agent
```

### Segmentation

A raw microphone stream carries no turn boundaries, and this plugin runs no OVOS
listener and no VAD model. Frames are accumulated per peer and segmented by
amplitude: the mean absolute amplitude of each frame is compared with a silence
threshold. Once speech is seen, a run of trailing silence (`SILENCE_FLUSH_MS`,
about 800 ms) ends the utterance and the buffer is sent to the ASR server. Speech
longer than 30 seconds is sent in parts. Silence before the speech is not sent,
except its last second. A satellite that runs its own voice
detection can send `recognizer_loop:record_end` to flush immediately, which gives
a precise cut without waiting for the silence timer.

This is a deliberately simple heuristic. It is correct for a push-to-talk or
VAD-gated satellite and adequate for an always-open mic in a quiet room. For
tighter control, do voice detection on the satellite and end each turn with
`record_end`.

### Audio format

A satellite sends speech as bare PCM samples or as a WAV file.

**Bare samples** have the format mono signed 16-bit PCM at 16 kHz (HIVEMIND-AUDIO-1 §2).
A binary frame states its sample rate and width in its metadata. This plugin does not
convert bare samples: a binary frame that states another format is rejected with a
`recognizer_loop:speech.recognition.unknown` message that has
`{"error": "unsupported_audio_format", ...}`. For a continuous stream the
satellite gets this message once, not once per chunk. Configure the satellite to match.

**A WAV file** states its own format. The plugin reads the rate, the width and the
channels from the header, and converts the audio to mono 16-bit at 16 kHz for the ASR server.
The header wins over a rate or a width in the metadata or in the message. HiveMind-voice-relay
before 1.4.2 sends its speech in this form.

| Property of the WAV file | Accepted |
|---|---|
| Sample rate | 8000 Hz to 384000 Hz |
| Samples | integer PCM of 8, 16, 24 or 32 bits |
| Channels | one or more. The plugin mixes them to one. |

A WAV file with other samples, for example float or mu-law, is refused.

In a microphone stream, a WAV header works at the start of the stream only, and the metadata of
each frame must state 16000 Hz and 16 bits.

### The base64 audio field

The `audio` field of `recognizer_loop:b64_audio` and
`recognizer_loop:b64_transcribe` carries base64 of bare samples or of a WAV file.
For bare samples in another format than the default, the message has the fields
`sample_rate` and `sample_width`. The ASR server gets these samples without a conversion.

### Other containers

Ogg, FLAC, RF64, AVI, and MP3 with an ID3 tag are refused on every path. The satellite gets the
answer of a failed recognition, and the server logs the reason.

An MP3 without an ID3 tag is not detected. It starts with two bytes that are also an
ordinary 16-bit sample, so a test for them can refuse real speech.

### Audio to the satellite

`speak:b64_audio.response` and the `TTS_AUDIO` binary frame both carry a complete WAV file.

## The Wyoming exchange

### ASR

```
open AsyncClient.from_uri(asr_uri)
  → Transcribe(language=lang)
  → AudioStart(rate, width, channels)
  → AudioChunk(audio=...)   × N
  → AudioStop()
  ← read events until Transcript  → .text
```

### TTS

```
open AsyncClient.from_uri(tts_uri)
  → Synthesize(text, voice name or language)
  ← AudioStart(rate, width, channels)
  ← AudioChunk(audio=...)   × N   (concatenated)
  ← AudioStop()
```

The concatenated PCM is wrapped in a WAV (RIFF) container before it is returned
to the satellite, so the satellite receives the same audio shape the OVOS-backed
sibling sends. Both exchanges run in short-lived connections, on one thread
for each satellite, so a slow server does not hold the other satellites.

There is one exception. When a satellite sends an utterance for the agent as one
binary payload (`STT_AUDIO_HANDLE`), the transport waits until the utterance is on
the agent bus. Messages from one satellite must reach the bus in the order received
(HIVEMIND-BRIDGE-1 §6), so a stop cannot overtake the speech before it. The other
satellites wait during this time. The wait includes the earlier requests of that
satellite, at most eight, and each one can take `timeout` seconds. Set a short
`timeout` when one server has many satellites. Speech in a microphone stream does not have this guarantee.

An `Error` event, a connection failure, a request longer than `timeout` or a missing
Transcript gives a logged error. At most eight requests of one satellite wait. The
next one fails at once.

## What the satellite receives

A microphone stream that has words gives the satellite a
`recognizer_loop:utterance` message with the transcript, and gives the same
utterance to the agent. A binary `STT_AUDIO_HANDLE` payload gives the utterance to
the agent only.

A failed recognition has `"error": "stt_failed"` in its answer:
`recognizer_loop:speech.recognition.unknown`,
`recognizer_loop:transcribe.response` or
`recognizer_loop:b64_transcribe.response`. Audio without words has no `error` field.

A failed synthesis gives `speak:synth.error` for `speak:synth`, and a null `audio`
field in `speak:b64_audio.response` for `speak:b64_audio`.

The `file_name` of a `TTS_AUDIO` frame comes from the audio content, so two
different replies have different names.

---
[Home](index.md) · [Configuration →](configuration.md)
