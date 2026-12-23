# hivemind-wyoming-binary-protocol documentation
<!-- agent-hint
covers: the reading order of the docs
source: docs/
generated: no
verify: diff <(ls docs/*.md | grep -v index.md | xargs -n1 basename | sort) <(grep -o '([a-z_]*\.md)' docs/index.md | tr -d '()' | grep -v README | sort)
see: ../README.md
-->

Speech-to-text and text-to-speech for HiveMind satellites on
[Wyoming](https://github.com/rhasspy/wyoming) servers. The [README](../README.md) has the
quickstart.

```mermaid
flowchart LR
    S[satellite] -- raw audio --> H[hivemind-core with this plugin]
    H -- audio --> A[Wyoming speech-to-text]
    A -- transcript --> H
    H -- utterance --> G[agent]
    G -- speak --> H
    H -- text --> T[Wyoming text-to-speech]
    T -- audio --> H
    H -- WAV --> S
```

| Page | What you get there |
| :--- | :--- |
| [Audio flow](audio_flow.md) | the audio modes, the segmentation and the Wyoming events |
| [Configuration](configuration.md) | each key, the language and the voice |
| [Operations](operations.md) | the Wyoming servers, the satellite, tests and new plugins |
