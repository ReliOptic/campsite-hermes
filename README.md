# Campsite for Hermes Agent

Talk to your [Hermes Agent](https://github.com/NousResearch/hermes-agent) from your phone, in a [Campsite](https://campsite.ing) camp. Hermes answers in the camp's thread. When it makes an HTML page (a chart, a status board, a game), the page arrives in the same camp and plays full screen.

To connect, the terminal shows a QR. You scan it with your phone and approve. You never type or paste a token.

<p>
  <img src="docs/approve.png" width="260" alt="Campsite on the phone: the machine's name, four letters that match the terminal, and Approve">
  <img src="docs/camp.png" width="260" alt="The camp's thread with Hermes, connected">
</p>

## Install

Requires Hermes 0.22.5 or newer.

```sh
hermes plugins install campsite-platform      # once listed in Hermes's plugin catalog
# or straight from this repository:
hermes plugins install ReliOptic/campsite-hermes
hermes plugins enable campsite-platform
hermes gateway setup                          # pick ⛺ Campsite
```

The setup does the following:

1. Shows a QR and four letters.
2. You scan the QR with your phone's camera. Campsite opens and shows the same four letters and your machine's name. Approve only if they match.
3. The terminal prints `✓ Campsite connected`.
4. Restart the gateway (`hermes gateway restart`).

If your phone has no camera, open the link printed under the QR on the phone instead.

A Hermes without the plugin catalog can use Campsite's standalone installer (campsite.ing/hermes/install.sh), which installs these same files and shows the same QR.

## How it works

- **Outbound only.** The adapter long-polls Campsite for your new messages (`GET /api/channel/updates`) and posts Hermes's answers (`POST /api/channel`). Nothing has to reach the machine Hermes runs on.
- **Connecting.** Connecting follows the device flow a TV sign-in uses:
  1. `POST /api/channel/link` returns a QR for a link id, four letters, and a device secret.
  2. The QR carries only the link id. That id cannot approve anything by itself.
  3. The device secret stays on the machine and collects the answer (`POST /api/channel/link/poll`).
  4. On approval, the plugin trades a one-time code for the camp's token (`POST /api/channel/pair`).
  5. A link lasts 10 minutes and works once.
- **One token speaks for one camp,** and only the camp's owner writes in it. Senders are fixed names (`owner`, and `ops` on ops.campsite.ing), never anything a message claims about itself.
- **Pages.** A whole HTML document in an answer, or an `.html` file Hermes sends (`MEDIA:/path/page.html`, up to 16 MB), becomes the camp's next page.
- **The guide.** One tool, `campsite_guide`, on the Campsite platform only: Hermes calls it before a page and gets Campsite's guide for making one, read fresh each time (`GET /api/channel/guide`), so pages follow Campsite's rules as they change without a plugin update.
- **One link, many faces.** A page with `<meta name="campsite-follow" content="KEY">` in its head replaces the camp's page for that KEY in place: same link, earlier versions kept. A match before, during and after is one page. A page without the tag is a new one.
- **Cron.** Jobs with `deliver: campsite` post to the camp named by `CAMPSITE_HOME_CHANNEL`.

## What it does on your machine (disclosure)

- **Network:**
  - It connects only to the Campsite address in `CAMPSITE_URL`, which defaults to `https://campsite.ing`. It does this to connect, to long-poll for messages, to read the guide, and to post answers, typing indicators and pages.
  - It makes no other network calls and sends no telemetry.
- **Credentials:**
  - It stores one credential, the camp's token (`CAMPSITE_TOKEN`), plus `CAMPSITE_URL`, `CAMPSITE_HOME_CHANNEL` and `CAMPSITE_ALLOWED_USERS`.
  - Hermes's own setup helpers save them; the plugin reads them through Hermes's scoped secrets.
  - It never reads `.env` or any other credential file itself.
- **Files:** It reads a file only when Hermes asks it to send one (an `.html` page or a document Hermes attaches). It writes no files.
- **Processes:**
  - It runs no shell commands and starts no processes.
  - Its only background work is the gateway's poll loop.
  - The QR step waits for a person, and it runs only in `hermes gateway setup`.
- **Python packages:** none beyond `httpx`, which Hermes already depends on.
- **Transport:** the token travels only over HTTPS. Plain HTTP is accepted for `localhost` alone (local development). Any other `CAMPSITE_URL` is refused before anything is sent.

## Configuration

| Variable | Meaning |
|---|---|
| `CAMPSITE_TOKEN` | The camp's token (`cs_…`), set by setup |
| `CAMPSITE_URL` | Campsite address, default `https://campsite.ing` |
| `CAMPSITE_HOME_CHANNEL` | The camp cron jobs deliver to, set by setup |
| `CAMPSITE_ALLOWED_USERS` | `owner,ops` |
| `CAMPSITE_ALLOW_ALL_USERS` | `true` to answer every message in the camp (only its owner can write there) |

## Security

Report a vulnerability privately through GitHub's "Report a vulnerability" (Security tab), not in a public issue.

## License

MIT

## Development

This repository is a copy of `next/plugin/hermes/campsite` in Campsite's own repository. Changes are made there and exported here. CI runs `hermes plugins validate --install-deps` on every push.
