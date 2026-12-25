#!/usr/bin/env python3
"""Build a reviewed Boomy 0.5 song3 project as loose native DLC (see docs/native/DLC.md)."""

import argparse
import json
import math
import re
import struct
import subprocess
import tempfile
from pathlib import Path

PPQ = 480


def require(ok, message):
    if not ok:
        raise ValueError(message)


def vlq(n):
    require(0 <= n < 1 << 28, "Invalid MIDI delta")
    data = [n & 127]
    while n >= 128:
        n >>= 7
        data.append(128 | (n & 127))
    return bytes(reversed(data))


def track(name, events):
    name = name.encode("ascii")
    body = bytearray(b"\0\xff\x03" + vlq(len(name)) + name)
    prev = 0
    for tick, event in sorted(events):  # note-off (0x80) before retrigger (0x90)
        body.extend(vlq(tick - prev) + event)
        prev = tick
    body.extend(b"\0\xff\x2f\0")
    return b"MTrk" + struct.pack(">I", len(body)) + body


def tempo_map(changes, bars):
    # Boomy's Animator uses zero-based boundaries. Its MidiMaker subtracts
    # another bar at every positive boundary, putting the two clocks apart.
    starts = [c["measure"] for c in changes] + [bars]
    require(starts[0] == 0 and starts == sorted(set(starts)), "Bad tempo boundaries")
    events = [(0, b"\xff\x58\x04\x04\x02\x18\x08")]
    duration = 0
    for c, end in zip(changes, starts[1:]):
        start, bpm = c["measure"], c["bpm"]
        require(
            isinstance(start, int) and 0 < bpm < math.inf, "Expected whole bars and positive BPM"
        )
        usec = round(60_000_000 / bpm)
        require(0 < usec < 1 << 24, "Tempo outside MIDI range")
        events.append((start * 4 * PPQ, b"\xff\x51\x03" + usec.to_bytes(3, "big")))
        duration += (end - start) * 4 * usec
    return events, duration / 1_000_000


def sample_note(snd):
    # Exported Sound's DTB: midi_note (symbol), index (int). The game
    # dispatches by this index, not by Boomy's hardcoded sound-name table.
    import_key = b"midi_note" + struct.pack(">I", 0x12)
    _, sep, data = snd.partition(import_key)
    require(sep and len(data) >= 4, "Missing midi_note in exported Sound")
    size = int.from_bytes(data[:4], "big")
    label = data[4 : 4 + size]
    index_key = struct.pack(">II", 5, 5) + b"index" + struct.pack(">I", 0)
    rest = data[4 + size :]
    require(
        rest.startswith(index_key) and len(rest) >= len(index_key) + 4,
        "Missing index in exported Sound",
    )
    n = struct.unpack_from(">I", rest, len(index_key))[0]
    pitch = ["c", "c#", "d", "d#", "e", "f", "f#", "g", "g#", "a", "a#", "b"][n % 12] + str(
        n // 12 - 2
    )
    require(n < 128 and label.lower() == pitch.encode(), "Sound note disagrees with index")
    return pitch, n


def practice(drums, library, dta, bars):
    labels = re.findall(r"\([a-g]#?-?\d+ (midi_\w+)\)", dta)
    require(len(labels) == len(drums), "Unrecognized Boomy midi_events mappings")
    events, mapping = [], {}
    for drum, label in zip(drums, labels):
        sound = drum["sound"]
        folder = library / "midi_bank" / sound
        require((folder / (sound + ".wav")).is_file(), f"Missing practice sample: {sound}")
        pitch, n = sample_note((folder / (sound + ".snd")).read_bytes())
        require(pitch not in mapping, f"Duplicate practice sample index: {pitch}")
        mapping[pitch] = label
        for step in drum["events"]:
            require(isinstance(step, int) and 0 <= step < bars * 8, "Bad practice event")
            tick = step * (PPQ // 2)
            events.extend([(tick, bytes([0x90, n, 100])), (tick + PPQ // 2, bytes([0x80, n, 0]))])
    lines = "".join(f"\n      ({k} {v})" for k, v in mapping.items())
    dta, count = re.subn(r"\(midi_events(?:\s*\([^()]*\))*\s*\)", "(midi_events" + lines + ")", dta)
    require(count == 1, "Missing or ambiguous midi_events block")
    return track("DRUMS", events), dta


def game_events(mid):
    require(
        mid[:14] == b"MThd" + struct.pack(">IHHH", 6, 1, 3, PPQ), "Unexpected Boomy MIDI header"
    )
    pos = 14
    for name in (None, b"EVENTS", b"DRUMS"):
        require(mid[pos : pos + 4] == b"MTrk", "Missing MIDI track")
        end = pos + 8 + int.from_bytes(mid[pos + 4 : pos + 8], "big")
        require(end <= len(mid), "Truncated MIDI track")
        if name:
            require(
                mid[pos + 8 : end].startswith(b"\0\xff\x03" + vlq(len(name)) + name),
                "Wrong MIDI track",
            )
        if name == b"EVENTS":
            events = mid[pos:end]
            require(
                all(x in events for x in (b"[music_start]", b"[music_end]", b"[end]")),
                "Missing song markers",
            )
        pos = end
    return events


def build(project, library, builder, stage):
    key = project.name
    require(re.fullmatch("[a-z0-9_]+", key), "Use a lowercase song key as the project folder name")
    require((project / ".boomy").read_bytes() == b"song3", "Expected song3 project")
    require((library / ".boomy").read_bytes() == b"mlib2", "Expected mlib2 library")
    song = json.loads((project / "song.json").read_bytes())
    require(set(song["timeline"]) == {"easy", "medium", "expert"}, "Missing difficulty")
    for drum in song["drums"]:
        require(re.fullmatch(r"\w+", drum["sound"]), "Invalid sample name")
    bars = len(song["timeline"]["expert"]["moves"])
    require(bars > 0 and song["tempoChanges"], "Empty chart or tempo map")
    for lane in [song["supereasy"]] + [t["moves"] for t in song["timeline"].values()]:
        require(
            [m["measure"] for m in lane] == list(range(1, bars + 1)), "Expected one move per bar"
        )
        for m in lane:
            path = [m[k] for k in ("move_origin", "move_song", "move", "clip")]
            require(all(re.fullmatch(r"[\w-]+", p) for p in path), "Invalid move path")
            require(library.joinpath(*path).is_file(), f"Missing clip: {path[-1]}")
    tempos, seconds = tempo_map(song["tempoChanges"], bars)
    audio = (project / (key + ".ogg")).read_bytes()
    last = audio.rfind(b"OggS")
    require(
        audio.startswith(b"OggS")
        and last > 0
        and b"\x01vorbis\0\0\0\0\x02D\xac\0\0" in audio[:100],
        "Expected stereo Vorbis at 44100 Hz",
    )
    require(
        abs(int.from_bytes(audio[last + 6 : last + 14], "little") / 44100 - seconds) < 0.01,
        "Audio length must match the chart within 10 ms",
    )
    assets = builder.parent / "Assets"
    request = {
        "path": str(project),
        "moves_path": str(library),
        "out_path": str(stage),
        "milo_template_path": str(assets / "template.milo_xbox"),
        "barks_template_path": str(assets / "barks_template.milo_xbox"),
        "songs_dta_path": str(assets / "songs.dta"),
        "total_measures": bars,
        "song_meta": dict(
            song["meta"], song_length=round(seconds * 1000), cover_image_path=key + "_keep.png"
        ),
        "timeline": song["timeline"],
        "practice": song["practice"],
        "supereasy": song["supereasy"],
        "tempo_change": song["tempoChanges"],
        "drums": song["drums"],
        "events": song["events"],
        "party_jumps": song["partyJumps"],
        "battle_steps": song["battleSteps"],
        "party_battle_steps": song["partyBattleSteps"],
        "bam_phrases": song["bamPhrases"],
        "dancer_faces": song["dancerFaces"],
        "compress": "fallback",
        "package": False,
    }
    subprocess.run([builder], input=json.dumps(request).encode(), check=True)
    root = stage / "songs" / key
    for suffix in (".milo_xbox", "_keep.png_xbox"):
        require((root / "gen" / (key + suffix)).stat().st_size, f"Empty {suffix}")
    mogg = (root / (key + ".mogg")).read_bytes()
    version, offset = struct.unpack_from("<II", mogg)
    require(version == 10 and mogg[offset:] == audio, "MOGG payload differs from input")
    dta = root.parent / "songs.dta"
    midi = root / (key + ".mid")
    raw = midi.read_bytes()
    drums, text = practice(song["drums"], library, dta.read_text(), bars)
    midi.write_bytes(raw[:14] + track(key, tempos) + game_events(raw) + drums)
    dta.write_text(
        text.replace(
            "(artist ",
            "(pronunciation ("
            + json.dumps(song["meta"]["name"], ensure_ascii=False)
            + "))\n   (artist ",
            1,
        )
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("project", type=Path)
    for name in ("library", "builder", "out"):
        p.add_argument("--" + name, type=Path, required=True)
    a = p.parse_args()
    project = a.project.resolve(strict=True)
    dest = a.out.resolve() / project.name
    require(not dest.exists() and not dest.is_symlink(), f"Refusing to replace {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".boomy-") as tmp:
        stage = Path(tmp)
        build(project, a.library.resolve(strict=True), a.builder.resolve(strict=True), stage)
        stage.rename(dest)
    print("Native package:", dest)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, struct.error) as e:
        raise SystemExit(f"Build stopped: {e}")
