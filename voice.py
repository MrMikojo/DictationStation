"""What Voice Setup learns: how loud your voice is, and words to spell your way."""
import difflib
import json
import os
import re

import numpy as np

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
DEFAULTS = {"min_level": 0.012,         # quietest volume that counts as speech
            "noise_ratio": 3.0,         # speech must be this many times louder than the room
            "mic": "",                  # part of Windows' name for it; empty = the Windows default
            "words": [], "voice_done": False}

PASSAGE = ("Um, hi there. Today I am, uh, planning a quick trip to the coast with some old friends. "
           "We leave early in the morning, so please remember the blue jacket, the tickets and, um, "
           "the spare keys. If it rains, you know, we can always stop for coffee on the way.")
FILLERS = {"um", "uh", "er", "hm"}


def load() -> dict:
    try:
        with open(PATH, encoding="utf-8") as f:
            saved = json.load(f)
        return DEFAULTS | {k: v for k, v in saved.items() if type(v) is type(DEFAULTS.get(k))}
    except (OSError, ValueError, AttributeError):
        return dict(DEFAULTS)


def save(settings: dict):
    with open(PATH, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)


def parse_words(text: str) -> list[str]:
    words = (" ".join(re.sub(r"[<>]", "", w).split())[:40] for w in re.split(r"[,\n]", text))
    return list(dict.fromkeys(w for w in words if w))[:50]


SILENT = 0.0006                         # a mic that never gets louder than this is muted or off


def measure(quiet: list[float], reading: list[float]) -> tuple[float, float] | str:
    """(min_level, noise_ratio) from the volumes of silence and of reading, or "silent" / "noisy"."""
    if not quiet or not reading:
        return "silent"
    talk = float(np.percentile(reading, 75))
    if talk < SILENT:
        return "silent"
    # The gaps between words count as quiet too, in case the reading started early.
    noise = max(min(float(np.percentile(quiet, 90)), float(np.percentile(reading, 15))), 1e-5)
    if talk < noise * 2.5:
        return "noisy"
    level = min(max((noise * talk) ** 0.5, talk * 0.12), talk * 0.5)
    return round(level, 5), round(min(max((talk / noise) ** 0.5, 1.5), 3.0), 2)


def match(heard: str) -> float:
    """How much of the passage was heard correctly, 0 to 1. Fillers don't count."""
    def words(s):
        return [w for w in re.findall(r"[a-z]+", s.lower().replace("i'm", "i am")) if w not in FILLERS]
    want, got = words(PASSAGE), words(heard)
    blocks = difflib.SequenceMatcher(None, want, got, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks) / len(want)
