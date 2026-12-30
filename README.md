# DictationStation

Dictation for Windows that listens to your edits. Double-tap **right Alt** in any app, speak, and double-tap again to insert the text at your cursor.

Say *"Email the team on Friday. Cut that. Email the team on Monday add a comma here after lunch"* and you get:

> Email the team on Monday, after lunch.

![Speaking a sentence, saying "cut that", and watching the text correct itself](docs/demo.gif)

## Setup

You need Windows and [Python 3.10 or newer](https://www.python.org/downloads/).

1. On this page, click **Code**, then **Download ZIP**, and unzip it. Or clone the repo.
2. Double-click `DictationStation.bat`. The first run installs what it needs into a `.venv` folder here.
3. Click the round **API** button, pick a provider, paste your key and press **Add**.
4. Close that window and **Voice Setup** opens: pick your mic and read four short texts aloud. They set the level for your normal and quiet voice, let you try the commands, and learn names it should spell right. You can skip or redo them.

| Provider | Cost | Get a key |
| --- | --- | --- |
| Groq (fastest) | Free plan, or paid | [console.groq.com/keys](https://console.groq.com/keys) |
| OpenAI | Paid | [platform.openai.com/api-keys](https://platform.openai.com/api-keys) |
| Gemini | Free plan, or paid | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) |

**One is enough.** If you add more, the next one takes over when one fails, in the order above.

<img src="docs/providers.png" width="400" alt="Add API Provider window with a dropdown, a key box and two connected providers">

The circle shows the status: grey is no key, green is ready, amber needs a look, red means nothing works.

Keys are stored in Windows Credential Manager, not in a file. You can also set `GROQ_API_KEY`, `OPENAI_API_KEY` or `GEMINI_API_KEY`. If you use OpenCode, a link can copy a key you already have there. The mic level, your dictionary and your corrections are saved in `.dictationstation` in your Windows user folder, so they survive updates; recordings aren't.

### Voice Setup

<img src="docs/voice-setup.png" width="480" alt="Voice Setup, step 1 of 4, with a short text to read aloud">

## Use

<img src="docs/main.png" width="360" alt="The main window with a green API circle and three buttons">

| Do this | To |
| --- | --- |
| Double-tap right Alt | Start, then insert the text |
| Esc | Throw the dictation away |

Things you can say: "cut that", "scratch that", "delete the last word", "add a comma here", "new line", "new paragraph", "change X to Y", "make this a list", "make that shorter".

Need the words themselves? Commands are judged by meaning, so "tell the editor to cut that scene" is typed as is. To be sure, say "quote" or "literally" first: "he yelled quote cut that".

### Your dictionary

<img src="docs/dictionary.png" width="560" alt="The dictionary, with two names and two shortcuts">

Click **Dictionary** to add:

- **Names and terms** it should spell your way: fill in only *Write*, such as "Kokoro".
- **Shortcuts**: say one thing, get another. Say "my calendar link" and it writes the real link. The replaced text is filled in on your PC and isn't sent to your provider.

A shortcut works every time you say the phrase, so pick one you wouldn't use in a normal sentence.

### When it gets one wrong

Click **Fix last result** and type what it should have written. The tool sends your last few corrections along as examples, so it learns what you mean as text, as a command, and as thinking out loud. It doesn't retrain the AI model.

## Good to know

- **Your speech and text are sent to the providers you connect.** Don't dictate passwords or secrets, and check each provider's data terms, especially on free plans.
- Providers have usage limits and may charge you, depending on your plan. Each pause uses one speech request.
- If no provider can transcribe and `openai-whisper` is installed (`.venv\Scripts\pip install openai-whisper`), local Whisper takes over. If the clean-up fails, your raw words are put on the clipboard.
- A moving wave shows it hears you until the first words appear. It lights up when it picks up speech.
- The text updates when you pause, not word by word. English only for now.
- Windows doesn't allow pasting into programs running as administrator.
- Copied text is put back on the clipboard afterwards; copied images and files are not.
- Nothing heard? The mic may be muted. Many headsets mute when the mic arm is up. Open **Voice setup** to see or change which mic is used.

## Files

| File | What it does |
| --- | --- |
| `dictationstation.py` | Shortcut, microphone, windows and paste |
| `voice.py` | Mic level, your dictionary and your corrections |
| `providers.py` | Providers, speech-to-text, spoken edit commands and key storage |

## License

MIT
