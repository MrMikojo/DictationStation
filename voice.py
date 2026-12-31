"""What the tool learns about you: voice level, your dictionary and your corrections."""
import copy
import difflib
import json
import os
import random
import re
from pathlib import Path

import numpy as np

# In the user's own folder, so a new copy of the app keeps everything.
PATH = str(Path.home() / ".dictationstation" / "settings.json")
OLD_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
DEFAULTS = {"min_level": 0.012,         # quietest volume that counts as speech
            "noise_ratio": 3.0,         # speech must be this many times louder than the room
            "mic": "",                  # part of Windows' name for it; empty = the Windows default
            "words": [], "heard_as": {}, # word -> how it was misheard
            "groups": {},               # word -> its box on the Extra page; words from the Dictionary have none
            "replacements": [],         # [what you say, what gets written] pairs
            "corrections": [],          # [speech, wanted text] pairs, newest last
            "voice_done": False}

# (title, what to do, text). The last page is extra: its text is written from the user's own words.
STEPS = (
    ("Your normal voice", "Stay quiet for two seconds, then read in your normal voice.",
     "Um, hi there. Did you hear about the trip? We are, uh, leaving early on Saturday with some old "
     "friends, so please remember the blue jacket, the tickets and the spare keys."),
    ("Your quiet voice", "Read this softly, like someone is asleep next door.",
     "The house is quiet and the rain has finally stopped. I am writing a short note before bed, "
     "because tomorrow will be a very busy day at the office."),
    ("Text, commands and thinking out loud", "Read all of it out loud. The parts in [brackets] are commands or thoughts, so they shouldn't be typed.",
     "Let's meet on Tuesday. [Cut that.] Let's meet on Friday after lunch. [Hmm, let me think, what else.] "
     "Please bring your laptop [add a comma here] a charger and some snacks."),
    ("People, places and phrases", "Tick what you want to add. Then the AI writes a text with your words for you to read.", ""),
)
GROUPS = {"people": "Please ask {}.", "places": "We are going to {}.", "phrases": "I often say {}."}
PRACTICE = 5                            # how many of each group to read at once
FILLERS = {"um", "uh", "er", "hm", "hmm"}
MAX_WORDS, MAX_REPLACEMENTS = 50, 200
MAX_EXAMPLES, MAX_EXAMPLE_CHARS = 12, 3000      # they are sent with every request, so keep them short


def load() -> dict:
    base = copy.deepcopy(DEFAULTS)
    try:
        if not os.path.exists(PATH) and os.path.exists(OLD_PATH):
            os.makedirs(os.path.dirname(PATH), exist_ok=True)
            os.replace(OLD_PATH, PATH)
        with open(PATH, encoding="utf-8") as f:
            saved = json.load(f)
        if not isinstance(saved, dict):
            return base
        for k, v in saved.items():
            if k not in DEFAULTS:
                continue
            expected = type(DEFAULTS[k])
            if expected is float and isinstance(v, (int, float)) and not isinstance(v, bool):
                base[k] = float(v)
            elif type(v) is expected:
                base[k] = v
        base["min_level"] = max(base["min_level"], 1e-5)
        base["noise_ratio"] = max(base["noise_ratio"], 1.2)
        return base
    except (OSError, ValueError, AttributeError):
        return base


def save(settings: dict):
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH + ".new", "w", encoding="utf-8") as f:       # a crash can't leave half a file
        json.dump(settings, f, indent=2, ensure_ascii=False)
    os.replace(PATH + ".new", PATH)


def parse_words(text: str) -> list[str]:
    words = (" ".join(re.sub(r"[<>]", "", w).split())[:40] for w in re.split(r"[,\n]", text))
    return list(dict.fromkeys(w for w in words if w))[:MAX_WORDS]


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


def lost_much(before: str, after: str) -> bool:
    """Whether an edit removed over a third of the text. Short texts change a lot easily, so they don't count."""
    old, new = before.lower().split(), after.lower().split()
    blocks = difflib.SequenceMatcher(None, old, new, autojunk=False).get_matching_blocks()
    return len(old) >= 8 and sum(b.size for b in blocks) < len(old) * 0.65


def match(passage: str, heard: str) -> float:
    """How much of the passage was heard correctly, 0 to 1. Fillers don't count."""
    def words(s):
        return [w for w in re.findall(r"[a-z]+", s.lower().replace("i'm", "i am")) if w not in FILLERS]
    want, got = words(passage), words(heard)
    if not want:
        return 0.0
    blocks = difflib.SequenceMatcher(None, want, got, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks) / len(want)


def grouped(settings: dict) -> dict[str, list[str]]:
    """The words of each box on the Extra page."""
    return {g: [w for w in settings["words"] if settings["groups"].get(w) == g] for g in GROUPS}


def add_to_group(settings: dict, group: str, text: str) -> str | None:
    """Add an entry to a list on the Extra page. Returns an error."""
    word = " ".join(re.sub(r"[<>]", "", text).split()).strip(" .,;")
    if not word:
        return "Type something first."
    if len(word) > 60:
        return "That's too long. Keep it under 60 letters."
    if word not in settings["words"]:
        if len(settings["words"]) >= MAX_WORDS:
            return f"The list is full ({MAX_WORDS} words)."
        settings["words"] = settings["words"] + [word]
    settings["groups"] = settings["groups"] | {word: group}
    return None


def remove_word(settings: dict, word: str):
    settings["words"] = [w for w in settings["words"] if w != word]
    for name in ("groups", "heard_as"):
        settings[name] = {w: x for w, x in settings[name].items() if w != word}


def pick(settings: dict, groups) -> dict[str, list[str]]:
    """A few words of each of these groups to practise with; other ones next time if there are many."""
    return {g: random.sample(words, min(len(words), PRACTICE))
            for g, words in grouped(settings).items() if g in groups}


def complete(picked: dict[str, list[str]], text: str) -> str:
    """The text to read, with a plain sentence for every word it left out."""
    text = " ".join(text.split())
    missing = [GROUPS[g].format(w) for g, words in picked.items() for w in words if w.lower() not in text.lower()]
    return " ".join([text, *missing]).strip()


def misheard(words: list[str], passage: str, heard: str) -> dict[str, str]:
    """{word: what was heard in its place, or "" if it was right}. Words it can't place are left out."""
    want = [m.group().lower() for m in re.finditer(r"\w+", passage)]
    found = list(re.finditer(r"\w+", heard))
    got = [m.group().lower() for m in found]
    same = {}
    for a, b, size in difflib.SequenceMatcher(None, want, got, autojunk=False).get_matching_blocks():
        same |= {a + i: b + i for i in range(size)}
    out = {}
    for word in words:
        parts = [w.lower() for w in re.findall(r"\w+", word)]
        start = next((i for i in range(len(want)) if want[i:i + len(parts)] == parts), None) if parts else None
        if start is None:
            continue
        end = start + len(parts)
        if all(i in same for i in range(start, end)):
            out[word] = ""
        elif (start == 0 or start - 1 in same) and (end == len(want) or end in same):   # its neighbours were heard
            first, last = same.get(start - 1, -1) + 1, same.get(end, len(got)) - 1
            if first <= last <= first + len(parts) + 1:
                out[word] = heard[found[first].start():found[last].end()][:60]
    return out


def _phrase(say: str) -> str:
    """A pattern for a spoken phrase, whatever capitals or commas end up in it."""
    return r"(?<!\w)" + r"[\s,\-]+".join(re.escape(w) for w in say.split()) + r"(?!\w)"


def spoken(replacements, raw: str) -> list[str]:
    """The phrases with a replacement that occur in this speech."""
    return [say for say, _ in replacements if re.search(_phrase(say), raw, re.I)]


def expand(replacements, text: str) -> str:
    """Swap each spoken phrase for its text, exactly as the user typed it."""
    if not replacements:
        return text
    pairs = sorted(replacements, key=lambda p: -len(p[0]))
    pattern = "|".join(f"({_phrase(say)})" for say, _ in pairs)

    def swap(m):
        write = next(w for (_, w), found in zip(pairs, m.groups()) if found)
        end = m.group("end")
        return write if end and write and write[-1] in ".!?" else write + end
    return re.sub(f"(?:{pattern})(?P<end>[.!?]?)", swap, text, flags=re.I)


def collapse(replacements, text: str) -> str:
    """The reverse of expand(), so a correction doesn't send the replaced text to the provider."""
    for say, write in sorted(replacements, key=lambda p: -len(p[1])):
        text = text.replace(write, say)
    return text


def add_entry(settings: dict, say: str, write: str) -> str | None:
    """Add to the dictionary: a word to spell right, or a replacement if `say` is given. Returns an error."""
    say, write = " ".join(say.split()).strip(" .,!?"), write.strip()
    if not write:
        return "Fill in what it should write."
    if not say or say == write:
        words = parse_words(write)
        if len(words) != 1 or "," in write or "\n" in write or len(write) > 40:
            return "One word or name at a time, up to 40 letters."
        if write not in settings["words"]:
            if len(settings["words"]) >= MAX_WORDS:
                return f"The list is full ({MAX_WORDS} words)."
            settings["words"] = settings["words"] + words
        return None
    if len(say) > 80 or len(write) > 4000:
        return "That's too long."
    kept = [r for r in settings["replacements"] if r[0].lower() != say.lower()]
    if len(kept) >= MAX_REPLACEMENTS:
        return f"The list is full ({MAX_REPLACEMENTS} replacements)."
    settings["replacements"] = kept + [[say, write]]
    return None


def spellings(settings: dict) -> tuple[str, ...]:
    heard = settings["heard_as"]
    return tuple(f"{w} (sometimes misheard as {heard[w]})" if w in heard else w for w in settings["words"])


def examples(settings: dict) -> tuple:
    """The newest corrections that fit the size limit, oldest first."""
    out, size = [], 0
    for pair in reversed(settings["corrections"][-MAX_EXAMPLES:]):
        size += len(pair[0]) + len(pair[1])
        if size > MAX_EXAMPLE_CHARS:
            break
        out.append(tuple(pair))
    return tuple(reversed(out))


def add_correction(settings: dict, said: str, wanted: str):
    kept = [c for c in settings["corrections"] if c[0] != said]
    settings["corrections"] = (kept + [[said, wanted]])[-MAX_EXAMPLES:]
