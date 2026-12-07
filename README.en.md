# KeyForge TCO Bot

A KeyForge bot for Keyteki-compatible tables. It chooses from the legal moves using its own hand and the public board.

- **Handwritten policies** score moves using card effects and the board position. The default Engine V3 develops the board. Other policies favor cycling cards, racing to forge or disrupting the opponent. [Try a handwritten policy](docs/quickstart.en.md#handwritten-policies)
- **KF-RP Mica** is a recurrent neural policy trained through self-play. It makes decisions from house calls to target selection. Try a released checkpoint or use the bundled referee to generate games and keep training. [Try Mica](docs/quickstart.en.md#kf-rp-mica)

[Run a bot at a table](docs/quickstart.en.md#play-at-a-keyteki-table) · [Documentation index (中文)](docs/README.md) · [中文](README.md)

Unofficial project. Original code and models are released under the [MIT License](LICENSE). Game material is attributed in [NOTICE](NOTICE.md).
