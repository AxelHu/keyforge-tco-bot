# Run a KeyForge bot

Use Linux or WSL for a managed online seat. Install Node.js 22.12–24.x and Python 3. The published Mica examples were tested on Linux x86-64 with Node.js 22.22.3, Python 3.11 and PyTorch 2.8.

```sh
git clone https://github.com/AxelHu/keyforge-tco-bot.git
cd keyforge-tco-bot
npm ci
npm run build
```

## Handwritten policies

Engine V3 is the default. Use the menu to inspect the five common policies, or add `--all` to include experimental and historical entries. The following commands run offline.

```sh
node bin/kf-auto.mjs strategies list
node bin/kf-auto.mjs strategies show tactical-style-engine-v3
```

## KF-RP Mica

Start with `main-50789`, the evaluated checkpoint used in the examples. From the repository root, create a Python environment and download its weights and matching parent file. The commands below use the GitHub CLI. You can also place the two files in `mica/.local/assets/` yourself. [Release downloads](https://github.com/AxelHu/keyforge-tco-bot/releases/tag/mica-v1.4-50824)

```sh
npm ci --prefix mica/prepared/training/node
python3.11 -m venv mica/.local/venv
. mica/.local/venv/bin/activate
python -m pip install -r mica/requirements.txt
gh release download mica-v1.4-50824 -R AxelHu/keyforge-tco-bot \
  -p main-50789.pt -p main-parent.pt -D mica/.local/assets
python mica/run.py serve --socket /tmp/mica.sock
```

Leave the service running. In a second terminal, run `node mica/demo.mjs /tmp/mica.sock` from the repository root. The demo sends a three-house choice to the model and prints the house it selects.

To train on fresh games, activate the same Python environment in the second terminal and run the following commands. The release referee includes 88 example decks across 11 sets. The first update collects four games using both seats and writes the checkpoint to `mica/.local/selfplay/learner/1.pt`. [Model architecture and evaluation results](../mica/README.md)

```sh
gh release download mica-v1.4-50824 -R AxelHu/keyforge-tco-bot \
  -p referee-v1.4.tar.gz -D mica/.local/assets
node mica/prepare.mjs
python mica/run.py train --out mica/.local/selfplay --games 4 --rounds 1 --workers 1
```

## Play at a Keyteki table

Install Chromium and generate a seat configuration. Substitute your site's origin, account, and the deck ID shown by that server.

```sh
npx playwright install chromium
node bin/kf-auto.mjs init \
  --directory "$PWD/.local/my-bot" \
  --origin 'https://your-keyteki.example' \
  --account 'YourAccount' --server-deck-id 12345 --deck-name 'Your deck name'
```

Set the account password in the generated `credentials.json`. The seat uses Engine V3 by default. To use Mica, start the inference service and set the seat's `self.mode` to `local-actor`. Put the socket path and the selected checkpoint's SHA-256 in `self.localActor`. [Seat configuration example](../mica/README.md#接入-keyteki-和福州服)

```sh
node bin/kf-auto.mjs preflight --config "$PWD/.local/my-bot/seat.json" --create-public
node bin/kf-auto.mjs seat create --config "$PWD/.local/my-bot/seat.json"
```

The first command checks local configuration. The second signs in and creates the room. For a casual room, set `room.gameType` to `casual` in the seat file before starting. See the [table operations guide](operations.md) for joining an existing room and [international TCO notes](international-tco.md) for site-specific behavior.
