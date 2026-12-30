# Operations
<!-- agent-hint
covers: servers, satellite setup, tests and plugin authoring
source: docker-compose.yml, tests/e2e/
generated: no
verify: grep -q '10300:10300' docker-compose.yml && grep -q '10200:10200' docker-compose.yml && grep -v '^verify:' docs/operations.md | grep -q 'hivemind-mic-sat$'
see: audio_flow.md
-->

## Running the Wyoming servers

The plugin needs a Wyoming ASR server and a Wyoming TTS server. A Home Assistant
user already runs these as the Wyoming Protocol add-ons and can point the server
straight at them. To run them standalone, the repo ships a compose stack:

```bash
docker compose up -d
docker compose logs -f          # first start downloads the model and voice
```

| Server | Image | Port |
|---|---|---|
| faster-whisper (ASR) | `rhasspy/wyoming-whisper` | `10300` |
| Piper (TTS) | `rhasspy/wyoming-piper` | `10200` |

Change the model or voice in `docker-compose.yml`: `--model base-int8` for
whisper (use `tiny-int8` on constrained hardware, `small-int8` for better
accuracy) and `--voice en_US-lessac-medium` for Piper.

Confirm a server is up:

```bash
nc -z 127.0.0.1 10300 && echo ASR up
nc -z 127.0.0.1 10200 && echo TTS up
```

## Satellite setup

A HiveMind satellite that streams `RAW_AUDIO` works, for example
[hivemind-mic-satellite](https://github.com/JarbasHiveMind/hivemind-mic-satellite).

Make its credentials on the server. A client can send only the message types that it has
permission for:

```bash
hivemind-core add-client --name my-satellite --allow recognizer_loop:utterance --allow speak:synth
```

| Type | Why the satellite needs it |
| :--- | :--- |
| `recognizer_loop:utterance` | the transcript of its audio goes to the agent in its name |
| `speak:synth` | the satellite asks for the audio of a reply. A satellite that is made with `prefer_b64=True` needs `speak:b64_audio` in its place |

On the satellite computer, with Python 3.11 or later, install it with a microphone plugin and a
voice activity plugin. The ALSA plugin compiles a package, so the computer needs a C compiler and
the ALSA headers (`build-essential`, `python3-dev` and
`libasound2-dev` on Debian).

The command `hivemind-mic-sat` reads the identity that `set-identity` saves:

```bash
pip install --pre hivemind-mic-satellite ovos-microphone-plugin-alsa ovos-vad-plugin-silero
hivemind-client --app mic-satellite set-identity --key <access-key> --password <password> \
    --host ws://<server-address> --port 5678
hivemind-client --app mic-satellite test-identity
hivemind-mic-sat
```

The satellite has voice activity detection and no wake word. It streams from the first speech
until six seconds of silence.

## Live round-trip test

The default test run leaves out `tests/e2e/test_live_roundtrip.py`. Name the file to run it against
two Wyoming servers, for example those of the compose stack:

```bash
docker compose up -d
WYOMING_ASR_URI=tcp://127.0.0.1:10300 \
WYOMING_TTS_URI=tcp://127.0.0.1:10200 \
    .venv/bin/python -m pytest tests/e2e/test_live_roundtrip.py -v -rs
```

The tests synthesize a phrase, give the audio to the speech-to-text server, and check the
transcript. A test is skipped when its server does not answer.

## Resource considerations

- One short-lived Wyoming connection is opened per utterance for ASR and per
  reply for TTS. There is no per-satellite model in this process. The models live
  in the Wyoming servers.
- Segmentation buffers audio per peer in memory until end-of-utterance, capped at
  30 seconds. A satellite that ends turns with `record_end` keeps buffers small.
- Scale by scaling the Wyoming servers. Several HiveMind servers and satellites can share one
  faster-whisper / Piper pair.

## Authoring a binary protocol plugin

Implement `BinaryDataHandlerProtocol` from `hivemind_plugin_manager.protocols` and
register it under the `hivemind.binary.protocol` entry-point group:

```toml
[project.entry-points."hivemind.binary.protocol"]
"my-binary-plugin" = "my_package:MyBinaryProtocol"
```

The three inbound handlers to implement are `handle_microphone_input`,
`handle_stt_transcribe_request`, and `handle_stt_handle_request`. TTS is driven by
`handle_agent_message()`, which takes `speak:synth` / `speak:b64_audio` before they reach
the agent bus. This package is
a worked example that backs all of them with Wyoming servers.

---
[← Configuration](configuration.md) · [Home](index.md)
