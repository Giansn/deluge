#!/usr/bin/env python3
"""Envelopes 2 to 4 at a note's end (patch 0027, upstream's 7403ae91 on release/1.3, after v1.3.1). Voice::noteOff()
sent the note-off to envelopes 1 and 2 only: 3 and 4 stayed at their sustain level while the note released, and so did
envelope 2 with its release at maximum.

A song with one synth and one note (1 s, the clip 8 s). Envelope 1 (the volume) has a long release, so the note sounds
on after its end; envelope 3 opens the LPF and has a short release, so the LPF must close soon after the note's end
and take the note away.
  case "short": envelopes 2, 3 and 4 with a short release (knob 10)
  case "max2":  the same, envelope 2 with its release at maximum (knob 50)
Checked in each:
  (1) the scenario: Voice::noteOff() was called once in the note's second, all envelopes at their sustain until then,
      envelope 1 in its release 0.6 s later (the voice still sounds)
  (2) 0.05 s after the note-off no envelope is in its attack, decay or sustain
  (3) 0.6 s after it: envelopes 3 and 4 have faded out (off, or below 5 % of their level at the note-off); envelope 2
      too ("short"), or it is still releasing, below its sustain level ("max2")
  (4) in the output: from the note to 0.6 s after its end the level falls by at least 20 dB more than envelope 1
      alone accounts for (the LPF has closed)
  (5) no crash, freeze or hang
On v1.3.1 and s9: (2), (3) and (4) fail; with 0027: PASS.

Usage: envelope_release_emu.py <deluge.elf> --tools PREFIX --build DIR --out DIR
Last line: PASS or FAIL (with the failed checks); exit 0/1."""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))  # beta-1.3/tests
sys.path.insert(0, os.path.join(HERE, "..", "features"))
import rig13  # noqa: E402,F401
import fuzz_ui  # noqa: E402
import stress_ui_emu as su  # noqa: E402
import make_sd  # noqa: E402
import numpy as np  # noqa: E402
from master_tune_emu import Capture  # noqa: E402
from unicorn.arm_const import UC_ARM_REG_R0  # noqa: E402

K = make_sd.knob
SR = 44100
NOTE_TICKS = 192  # 1 s at 120 BPM
STAGES = ["ATTACK", "HOLD", "DECAY", "SUSTAIN", "RELEASE", "FAST_RELEASE", "OFF"]
CASES = {"short": 10, "max2": 50}  # envelope 2's release


def build_card(path, release2):
    make_sd.kit = lambda lengths: ("", "")
    make_sd.audio_track = lambda lengths: ("", "")
    make_sd.drone = lambda *args, **kwargs: ""
    make_sd.chord_rows = lambda octave, velocity=90: [("y", 48, [(0, NOTE_TICKS, 90)], None)]

    def env(release):
        return dict(attack=K(0), decay=K(5), sustain=K(40), release=K(release))
    params = dict(lpfFrequency=K(8), lpfResonance=K(0), reverbAmount=K(0), delayFeedback=K(0))
    sound, clip = make_sd.synth("ENVS", make_sd.SAW, make_sd.SAW, 1, params, env(38), env(release2),
                                [("velocity", "volume", 25), ("envelope3", "lpfFrequency", 45),
                                 ("envelope2", "pan", 1), ("envelope4", "pan", 1)])  # Only used envelopes run
    envelope2 = f"<envelope2{make_sd.attrs(env(release2), 5)} />\n"
    assert clip.count(envelope2) == 1
    more = "".join(f"\t\t\t\t<envelope{n}{make_sd.attrs(env(10), 5)} />\n" for n in (3, 4))
    clip = clip.replace(envelope2, envelope2 + more)
    make_sd.synths = lambda: [(sound, clip)]
    files, lengths = make_sd.samples()
    files["SONGS/DEFAULT.XML"] = make_sd.song_xml(lengths, 1, 1).encode()
    make_sd.fat32.build(path, files)


def rms_db(x):
    return 20 * float(np.log10(max(1e-12, np.sqrt(np.mean(x * x)))))


def run_case(a, name, fails):
    image = os.path.join(a.out, f"{name}.img")
    if os.path.exists(image):
        os.remove(image)
    build_card(image, CASES[name])
    rig = fuzz_ui.boot("v13", a.elf, a.tools, a.build, image, True)
    emu, sym = rig.emu, rig.emu.sym
    inp = fuzz_ui.Inputs(rig, "v13")
    env_off, env_size, state_off, value_off = su.gdb_ints(emu, [
        "list Voice::noteOff", "print (int)&((Voice*)0)->envelopes", "print sizeof(Envelope)",
        "print (int)&((Envelope*)0)->state", "print (int)&((Envelope*)0)->lastValue"])
    cap = Capture(emu)
    offs = []
    res = {}

    def envelopes(voice):
        at = [voice + env_off + e * env_size for e in range(4)]
        return [(STAGES[emu.u8(p + state_off)], emu.u32(p + value_off)) for p in at]

    def on_note_off(e):
        voice = e.uc.reg_read(UC_ARM_REG_R0)
        offs.append((voice, cap.mark(), envelopes(voice)))
    emu.intercept(sym.find("_ZN5Voice7noteOffE"), on_note_off)
    emu.uc.ctl_flush_tb()
    try:
        inp.button("PLAY", True)
        rig.tm(0.02, "PLAY")
        inp.button("PLAY", False)
        for _ in range(150):
            if offs:
                break
            rig.tm(0.01, "the note")
        if not offs:
            fails.append(f"{name}: (1) no note-off")
            raise su.Stop("no note-off")
        voice, mark, before = offs[0]
        res["at_note_off"] = before
        rig.tm(0.05, "0.05 s after the note-off")
        res["after_0.05s"] = soon = envelopes(voice)
        rig.tm(0.55, "0.6 s after the note-off")
        res["after_0.6s"] = late = envelopes(voice)
        rig.tm(0.3, "the note's release")
        at = mark + int(0.6 * SR)
        fall = rms_db(cap.mono(mark - 8820, mark - 200)) - rms_db(cap.mono(at, at + 8620))
        envelope1 = 20 * float(np.log10(before[0][1] / max(1, late[0][1])))
        res["fall_db"] = dict(output=round(fall, 1), envelope_1=round(envelope1, 1))
        res["note_offs"] = len(offs)
        if len(offs) != 1 or any(s != "SUSTAIN" for s, _ in before) or late[0][0] != "RELEASE":
            fails.append(f"{name}: (1) {len(offs)} note-offs, envelopes then {before}, 0.6 s later {late}")
        stuck = [e + 1 for e, (s, _) in enumerate(soon) if s in STAGES[:4]]
        if stuck:
            fails.append(f"{name}: (2) after the note-off envelopes {stuck} still at {[soon[e - 1][0] for e in stuck]}")
        faded = [s == "OFF" or v < 0.05 * v0 for (s, v), (_, v0) in zip(late, before)]
        two_ok = faded[1] if name == "short" else late[1][0] == "RELEASE" and late[1][1] < before[1][1]
        if not two_ok or not faded[2] or not faded[3]:
            fails.append(f"{name}: (3) 0.6 s after the note-off {late}")
        if fall - envelope1 < 20:
            fails.append(f"{name}: (4) the LPF hasn't closed: the output -{fall:.1f} dB, envelope 1 -{envelope1:.1f} dB")
    except su.Stop as ex:
        res["stopped"] = str(ex)
    if rig.problems or rig.error_popups():
        fails.append(f"{name}: (5) {rig.problems[:3]} {rig.error_popups()[:3]}")
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("elf")
    ap.add_argument("--tools", required=True)
    ap.add_argument("--build", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    fails, report = [], {}
    for name in CASES:
        report[name] = run_case(a, name, fails)
        print(name, json.dumps(report[name], default=str), flush=True)
    json.dump(dict(elf=a.elf, cases=report, fails=fails), open(os.path.join(a.out, "envelope_release.json"), "w"),
              indent=1, default=str)
    print("PASS: every envelope releases at the note's end" if not fails else "FAIL: " + "; ".join(fails))
    sys.exit(0 if not fails else 1)


if __name__ == "__main__":
    main()
