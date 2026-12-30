# AGENTS.md

`hivemind-wyoming-binary-protocol` is a binary protocol plugin of hivemind-core that uses
Wyoming servers for speech.

## Layout

- `hivemind_wyoming_binary_protocol/protocol.py`: the handlers, the WAV conversion, the segmentation, the bus events.
- `hivemind_wyoming_binary_protocol/client.py`: the Wyoming requests.
- `tests/test_protocol.py`: the handlers and the audio formats, with a stub for the Wyoming calls.
- `tests/test_wyoming_server.py`: the plugin with a Wyoming server in the process.
- `tests/test_one_component_answers.py`: hivemind-core with one satellite and a second service that answers the same requests.
- `tests/e2e/test_wav_speech.py`: the same server with hivemind-core and two satellites.
- `tests/e2e/test_live_roundtrip.py`: needs real servers.

## Setup and tests

```bash
uv venv .venv
uv pip install --python .venv/bin/python --prerelease=allow -e ".[test]"
.venv/bin/python -m pytest -q
```

## Rules

- The transcript, error and speech messages to the satellite are the same as those of `hivemind-audio-binary-protocol`.
- Change the configuration keys and `docs/configuration.md` together.
- Do not edit `version.py`.
