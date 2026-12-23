# AGENTS.md

`hivemind-wyoming-binary-protocol` is a binary protocol plugin of hivemind-core that uses
Wyoming servers for speech.

## Layout

- `hivemind_wyoming_binary_protocol/protocol.py`: the handlers, the segmentation, the bus events.
- `hivemind_wyoming_binary_protocol/client.py`: the Wyoming requests.
- `tests/`: tests with a Wyoming server in the process. `tests/e2e/test_wav_speech.py` adds hivemind-core and two satellites.
  `tests/e2e/test_live_roundtrip.py` needs real servers.

## Setup and tests

```bash
uv venv .venv
uv pip install --python .venv/bin/python --prerelease=allow -e ".[test]" hivemind-core
.venv/bin/python -m pytest -q
```

## Rules

- The transcript, error and speech messages to the satellite are the same as those of `hivemind-audio-binary-protocol`.
- Change the configuration keys and `docs/configuration.md` together.
- Do not edit `version.py`.
