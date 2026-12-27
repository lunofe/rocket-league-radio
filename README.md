# Rocket League Radio

Lists which songs are in which Rocket League playlist, with the titles and artists the game itself shows. The data comes straight from Rocket League and Psyonix's own server, not from wikis or community lists, and it refreshes itself.

A weekly GitHub Actions run rebuilds `playlists.js`. Rocket League is free on the Epic Games Store, so the job downloads just the few files it needs with [legendary](https://github.com/derrod/legendary) (about 180 MB, not the 44 GB game), reads the build secret out of the game's exe, fetches the live config with it, and commits `playlists.js` only when something actually changed.

```mermaid
flowchart LR
    actions["GitHub Actions<br/>weekly"] --> legendary["legendary<br/>selective download"]
    legendary --> exe["RocketLeague.exe"]
    legendary --> locale["Coalesced_INT.bin"]
    legendary --> banks["MX_*.bnk"]

    exe -->|build secret| server["Psyonix config server"]
    server -->|playlists, titles, Spotify links| export["export.py"]
    locale -->|titles, artists, playlist names| export
    banks -->|markers, songs not live yet| export
    export --> js["playlists.js"]
    js --> pages["GitHub Pages"]
```

| Source                | Content                                                  | Format                                  |
| --------------------- | -------------------------------------------------------- | --------------------------------------- |
| Psyonix config server | playlists and their order, text overrides, Spotify links | JSON                                    |
| `RocketLeague.exe`    | the build secret the server requires                     | obfuscated constant in the exe          |
| `Coalesced_INT.bin`   | all English texts of the game                            | AES-256-ECB, file → section → key/value |
| `MX_*.bnk`            | songs and their markers                                  | Wwise sound banks                       |

## How the game builds a playlist

1. **Playlists:** `MusicThemeConfig` in the server config defines which playlists exist and what they contain.
2. **Markers:** A playlist entry only holds an internal track name. The sound bank leads from there to the audio file, which contains a marker.
3. **Titles:** The game looks up the marker in the sections `MusicTitle` and `MusicArtist`. Texts from the server (`LocalizationConfig`) take precedence.

Example: `RadioClassics_Vol3_01` → marker `Blink182_AllTheSmallThings` → "All The Small Things" by "blink-182"

## Song status

| `status`   | Meaning                                                                | Detected by                                                              |
| ---------- | ---------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| `live`     | is in a playlist                                                       | `Playlists` in the server config                                         |
| `opening`  | played when the game starts (also at the top of the file as `opening`) | also listed in `TitleTracks`                                             |
| `not_live` | installed but not released                                             | in `MX_OST_Season<N>.bnk` of the current season, but not in any playlist |

`not_live` songs usually have no title and artist yet; those fields are `null`. The suffix `_RLedit` marks the shortened version of a song and is not listed separately.

## Setup

One throwaway Epic account (with Rocket League added to its library) feeds the whole thing. Repository secrets:

- **`EPIC_USER_JSON`** (required): the Epic login. Install legendary, run `legendary auth`, then paste the contents of `~/.config/legendary/user.json`.
- **`GH_PAT`** (optional): a fine-grained token for this repo with *Secrets: read and write*. With it, each run saves the refreshed Epic login back, so the login never   needs renewing. Without it, re-run `legendary auth` and update `EPIC_USER_JSON` if the token ever expires.

Then enable **GitHub Pages** (Settings → Pages → deploy from branch, `main`, `/root`). The job pushes with the built-in token, which rebuilds Pages automatically.

## Running it by hand

```sh
pip install -r requirements.txt
legendary install Sugar --base-path _rl \
  --prefix TAGame/CookedPCConsole/Coalesced_INT.bin \
  --prefix TAGame/CookedPCConsole/MX_ \
  --prefix Binaries/Win64/RocketLeague.exe \
  --download-only --skip-sdl --yes
python export.py --root _rl/rocketleague   # writes playlists.js
```

## When something breaks

- **The run fails at the config step:** Psyonix changed the endpoint. The URL is `CONFIG_URL` at the top of `export.py`; the `-1248469100` config id is the likely culprit.
- **"Build secret did not decode as expected":** the exe layout changed; `read_secret` in `export.py` needs adjusting.
- **Error while reading the texts:** `LOCALE_KEY` has changed. The game computes it in `RocketLeague.exe`, in the function that loads `%sCoalesced_%s.bin`: eight fixed 32-bit values, each combined via CRC32 (polynomial `04C11DB7`) with the game name `TA` and the start value `C1832A9E`.
- **A `live` song has no title:** compare its marker in `playlists.js` with the keys under `MusicTitle`.
