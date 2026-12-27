#!/usr/bin/env python3
"""Build playlists.js from Rocket League's game files and the live PsyNet config.

Point --root at a Rocket League install (in CI, the handful of files legendary
downloads). The build secret is read straight from the game's exe, used to fetch
the live config, and combined with the game's text and sound-bank files.
See README.md for how it all fits together.
"""
import argparse
import json
import re
import struct
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# The config id and platform are part of the URL Rocket League itself calls.
CONFIG_URL = ("https://config.psynet.gg/v2/Config/BattleCars/-1248469100"
              "/Prod/Steam/INT/?buildSecret={secret}")

# AES-256 key of Coalesced_*.bin (origin: README, "When something breaks")
LOCALE_KEY = "d78c324a9442943c6d65ce9881854c416899220cc7a14640939b963c932a6faf"


def u32(data, offset):
    return struct.unpack_from("<I", data, offset)[0]


# --- 1. Build secret: deobfuscated straight from the game exe -------------------

def read_secret(exe):
    """RocketLeague's UPsyNet::GetBuildSecret just XOR-decodes a constant and
    returns it. Find that function via the native-registration name and undo the
    4-byte XOR. No fixed addresses, so it survives new builds."""
    import pefile
    from capstone import Cs, CS_ARCH_X86, CS_MODE_64

    pe = pefile.PE(str(exe), fast_load=True)
    base = pe.OPTIONAL_HEADER.ImageBase
    secs = [(base + s.VirtualAddress, s.PointerToRawData, s.SizeOfRawData) for s in pe.sections]
    text = next(s for s in pe.sections if s.Name.rstrip(b"\0") == b".text")
    text_lo = base + text.VirtualAddress
    text_hi = text_lo + text.Misc_VirtualSize
    data = exe.read_bytes()

    def to_off(va):
        for va0, ptr, size in secs:
            if va0 <= va < va0 + size:
                return ptr + (va - va0)
    def to_va(off):
        for va0, ptr, size in secs:
            if ptr <= off < ptr + size:
                return va0 + (off - ptr)

    name = data.find(b"UPsyNet_XexecGetBuildSecret")
    thunk = struct.unpack_from("<Q", data, data.find(struct.pack("<Q", to_va(name))) + 8)[0]

    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True

    def disasm(va, length):
        return md.disasm(data[to_off(va):to_off(va) + length], va)

    # The script thunk just calls the real function; take its first in-module call.
    real = next(int(i.op_str, 16) for i in disasm(thunk, 160)
                if i.mnemonic == "call" and i.op_str.startswith("0x")
                and text_lo <= int(i.op_str, 16) < text_hi)

    # The real function's first two RIP-relative LEAs bracket the XOR'd buffer;
    # the 4-byte key sits right after it.
    leas = []
    for ins in disasm(real, 400):
        if ins.mnemonic == "lea" and "rip" in ins.op_str:
            leas.append(ins.address + ins.size + ins.operands[1].mem.disp)
            if len(leas) == 2:
                break
    cipher = data[to_off(leas[0]):to_off(leas[1])]
    key = data[to_off(leas[1]):to_off(leas[1]) + 4]
    secret = bytes(c ^ key[i % 4] for i, c in enumerate(cipher)).split(b"\0")[0].decode()
    if not re.fullmatch(r"[0-9a-f]{64}", secret):
        raise SystemExit("Build secret did not decode as expected; the exe layout may have changed.")
    return secret


def load_config(exe):
    """Fetch the live music config from PsyNet using the secret from the exe."""
    url = CONFIG_URL.format(secret=read_secret(exe))
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    config = json.loads(urllib.request.urlopen(request, timeout=60).read())
    if "MusicThemeConfig" not in json.dumps(config)[:1_000_000] and "MusicThemeConfig" not in config:
        raise SystemExit("Config response has no MusicThemeConfig; the endpoint may have changed.")
    return config


# --- 2. Language file: titles, artists, playlist names --------------------------

def load_texts(cooked, config):
    """{(section, key): text} from Coalesced_INT.bin, overridden by the server."""
    data = subprocess.run(["openssl", "enc", "-d", "-aes-256-ecb", "-nopad", "-K", LOCALE_KEY],
                          input=(cooked / "Coalesced_INT.bin").read_bytes(),
                          capture_output=True, check=True).stdout
    pos = 0

    def number():
        nonlocal pos
        pos += 4
        return struct.unpack_from("<i", data, pos - 4)[0]

    def string():  # negative length = UTF-16, positive = Latin-1
        nonlocal pos
        n = number()
        size, encoding = (-2 * n, "utf-16le") if n < 0 else (n, "latin1")
        pos += size
        return data[pos - size:pos].decode(encoding).rstrip("\0")

    texts = {}
    for _ in range(number()):
        file = string().lower()
        for _ in range(number()):
            section = string().lower()
            for _ in range(number()):
                key, value = string().lower(), string()
                if file.endswith("tagame.int"):
                    texts.setdefault((section, key), value)
    for o in config["LocalizationConfig"]["Overrides"]:
        if o["Package"].lower() == "tagame":
            texts[o["Section"].lower(), o["Key"].lower()] = o["Value"]
    return texts


# --- 3. Sound banks: track name -> marker in the audio file --------------------

EVENT, ACTION, SEGMENT, TRACK = 4, 3, 10, 11  # Wwise object types


def read_label(audio):
    i = audio.find(b"labl", 0, 4096)
    return audio[i + 12:i + 8 + u32(audio, i + 4)].split(b"\0")[0].decode("latin1") if i >= 0 else None


class SoundBanks:
    def __init__(self, cooked):
        self.cooked = cooked
        self.objects = {}  # ID -> (type, content)
        self.labels = {}   # audio ID -> marker
        self.by_bank = {}  # bank name -> markers
        for path in cooked.glob("MX_*.bnk"):
            self._read_bank(path)

    def _read_bank(self, path):
        data, pos, chunks = path.read_bytes(), 0, {}
        while pos + 8 <= len(data):
            size = u32(data, pos + 4)
            chunks[data[pos:pos + 4]] = data[pos + 8:pos + 8 + size]
            pos += 8 + size
        index, audio = chunks.get(b"DIDX", b""), chunks.get(b"DATA", b"")
        labels = {i: read_label(audio[start:start + size])
                  for i, start, size in struct.iter_unpack("<III", index)}
        self.labels.update(labels)
        self.by_bank[path.stem] = {l for l in labels.values() if l}
        objects, pos = chunks.get(b"HIRC", bytes(4)), 4
        for _ in range(u32(objects, 0)):
            size, object_id = struct.unpack_from("<II", objects, pos + 1)
            self.objects[object_id] = objects[pos], objects[pos + 9:pos + 5 + size]
            pos += 5 + size

    def marker(self, name):
        """Event 'Play_<name>' -> action -> segment -> track -> audio file -> marker"""
        event_id = 2166136261  # Wwise IDs are FNV-1 hashes of the name
        for c in f"play_{name}".lower().encode():
            event_id = (event_id * 16777619 & 0xFFFFFFFF) ^ c
        kind, event = self.objects.get(event_id, (None, b""))
        if kind != EVENT:
            return name
        for i in range(event[0]):
            kind, action = self.objects.get(u32(event, 1 + 4 * i), (None, b""))
            if kind != ACTION:
                continue
            kind, segment = self.objects.get(u32(action, 2), (None, b""))
            if kind != SEGMENT:
                continue
            for pos in range(len(segment) - 3):
                kind, track = self.objects.get(u32(segment, pos), (None, b""))
                if kind == TRACK:
                    return self._source_label(u32(track, 10)) or name
        return name

    def _source_label(self, audio_id):
        path = self.cooked / f"{audio_id}.wem"
        if not self.labels.get(audio_id) and path.exists():
            self.labels[audio_id] = read_label(path.read_bytes())
        return self.labels.get(audio_id)


# --- Putting it together -----------------------------------------------------------

def base(name):
    """'_RLedit' is the shortened version of the same song."""
    return name.lower().removesuffix("_rledit")


def build(config, cooked):
    texts, banks = load_texts(cooked, config), SoundBanks(cooked)
    theme = config["MusicThemeConfig"]["Theme"]
    # Without Spotify's tracking parameter "?si=..."
    urls = {t["Name"].lower(): t.get("ExternalUrl", "").split("?si=")[0] or None
            for t in config["MusicUrlConfig"]["Tracks"]}

    def cue(track):  # "AkSoundCue'MX_OST_Season25.ALIBI_SlaptheHalls'" -> "ALIBI_SlaptheHalls"
        return track["Track"].split("'")[1].split(".")[-1]

    def song(name, status, marker=None):
        marker = marker or banks.marker(name)
        key = marker.lower()
        return {"id": name, "marker": marker, "artist": texts.get(("musicartist", key)),
                "title": texts.get(("musictitle", key)), "url": urls.get(key), "status": status}

    opening = {base(cue(t)) for t in theme.get("TitleTracks", [])}
    playlists = [{
        "id": p["Name"],
        "name": texts.get(("musicplaylist_ta", p["Name"].lower())),
        "default": p.get("bDefaultSelected", False),
        "tracks": [song(cue(t), "opening" if base(cue(t)) in opening else "live") for t in p["Tracks"]],
    } for p in theme["Playlists"]]

    # Current season: songs already in the sound bank but not in any playlist
    used = {base(t["marker"]) for p in playlists for t in p["tracks"]}
    seasons = [p for p in playlists if re.fullmatch(r"Season\d+", p["id"])]
    if seasons:
        current = max(seasons, key=lambda p: int(p["id"][6:]))
        for marker in sorted(banks.by_bank.get(f"MX_OST_{current['id']}", ())):
            if marker.lower() == base(marker) and base(marker) not in used:
                current["tracks"].append(song(marker, "not_live", marker))

    return {"opening": [song(cue(t), "opening") for t in theme.get("TitleTracks", [])],
            "playlists": playlists}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("rocketleague"),
                        help="Rocket League install dir (has TAGame/ and Binaries/)")
    parser.add_argument("--out", type=Path, default=Path(__file__).with_name("playlists.js"))
    args = parser.parse_args()

    config = load_config(args.root / "Binaries/Win64/RocketLeague.exe")
    data = build(config, args.root / "TAGame/CookedPCConsole")

    # checked_date = this run; content_date only moves when the music actually changed.
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    content_date = now
    if args.out.exists():
        old = json.loads(args.out.read_text()[len("const data = "):].rstrip().rstrip(";"))
        if old.get("opening") == data["opening"] and old.get("playlists") == data["playlists"]:
            content_date = old.get("content_date") or old.get("config_date") or now
    args.out.write_text("const data = " + json.dumps(
        {"content_date": content_date, "checked_date": now, **data},
        indent=1, ensure_ascii=False) + ";\n", encoding="utf-8")

    songs = [t for p in data["playlists"] for t in p["tracks"]]
    print(f"{len(data['playlists'])} playlists, {len(songs)} entries -> {args.out.name} "
          f"(new song {content_date}, checked {now})")
    for t in songs:
        if t["status"] != "live" or not (t["title"] and t["artist"]):
            print(f"  {t['status']:9} {t['id']}" + ("" if t["title"] and t["artist"] else "  (no title/artist)"))


if __name__ == "__main__":
    main()
