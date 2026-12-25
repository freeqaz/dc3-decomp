"""No game assets or Boomy install required."""

import struct
import tempfile
import unittest
from pathlib import Path

from scripts.dlc import build_boomy as b


class BoomyTests(unittest.TestCase):
    def test_tempo_boundary_is_zero_based(self):
        changes = [{"measure": 0, "bpm": 120}, {"measure": 2, "bpm": 60}]
        events, duration = b.tempo_map(changes, 3)
        self.assertEqual(duration, 8)
        self.assertEqual(events[-1][0], 3840)
        self.assertIn(b"\x9e\x00\xff\x51\x03\x0f\x42\x40", b.track("test", events))
        for invalid in (changes[1:], changes[::-1], changes + changes[1:]):
            with self.assertRaises(ValueError):
                b.tempo_map(invalid, 3)

    def test_preserve_game_markers(self):
        markers = [b"[music_start]", b"[preview]", b"[music_end]", b"[end]"]
        track = b.track(
            "EVENTS", [(480 * i, bytes([255, 1, len(m)]) + m) for i, m in enumerate(markers)]
        )
        header = b"MThd" + struct.pack(">IHHH", 6, 1, 3, 480)
        mid = header + b.track("test", []) + track + b.track("DRUMS", [])
        self.assertEqual(b.game_events(mid), track)
        for bad in (mid[:-1], mid.replace(b"[end]", b"[bad]"), mid.replace(b"EVENTS", b"WRONG!")):
            with self.assertRaises(ValueError):
                b.game_events(bad)

    def test_sample_index_wins_over_builder_defaults(self):
        sound = b"midi_note" + struct.pack(">II3sII5sII", 18, 3, b"C#0", 5, 5, b"index", 0, 25)
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            sample = lib / "midi_bank/snare"
            sample.mkdir(parents=True)
            (sample / "snare.wav").write_bytes(b"sample")
            (sample / "snare.snd").write_bytes(sound)
            drum = {"sound": "snare", "events": [0, 1]}
            track, dta = b.practice([drum], lib, "(midi_events (a0 midi_snare))", 1)
            self.assertIn("(c#0 midi_snare)", dta)
            self.assertIn(b"\x90\x19\x64\x81\x70\x80\x19\x00\x00\x90\x19", track)
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                b.practice([drum, drum], lib, "(midi_events (a0 midi_snare) (a0 midi_snare))", 1)
        with self.assertRaises(ValueError):
            b.sample_note(sound[:-1] + b"\x18")
