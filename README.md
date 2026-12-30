# DictationStation

Dictation for Windows that listens to your edits. Double-tap **right Alt** in any app, speak, and double-tap again to insert the text at your cursor.

Say *"Email the team on Friday. Cut that. Email the team on Monday add a comma here after lunch"* and you get:

> Email the team on Monday, after lunch.

## Setup

You need Windows and [Python 3.10 or newer](https://www.python.org/downloads/).

1. On this page, click **Code**, then **Download ZIP**, and unzip it. Or clone the repo.
2. Double-click `DictationStation.bat`. The first run installs what it needs into a `.venv` folder here.
3. Click the round **API** button, paste a key from any provider below, and press **Test and save**.

| Provider | Speech | Edits | Get a key |
| --- | --- | --- | --- |
| Groq (fastest) | Yes | Yes | [console.groq.com/keys](https://console.groq.com/keys) |
| Gemini | Yes | Yes | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) |
| OpenRouter | No | Yes | [openrouter.ai/settings/keys](https://openrouter.ai/settings/keys) |

**Groq or Gemini alone is enough.** Add more than one and they back each other up, in the order above.

The circle shows the status: grey is no key, green is ready, amber needs a look, red means nothing works.

Keys are stored in Windows Credential Manager, not in a file. You can also set `GROQ_API_KEY`, `GEMINI_API_KEY` or `OPENROUTER_API_KEY`. If you use OpenCode, a button can copy a key you already have there.

## Use

| Do this | To |
| --- | --- |
| Double-tap right Alt | Start, then insert the text |
| Esc | Throw the dictation away |

Things you can say: "cut that", "scratch that", "delete the last word", "add a comma here", "new line", "new paragraph", "change X to Y", "make this a list", "make that shorter".

Need the words themselves? Commands are judged by meaning, so "tell the editor to cut that scene" is typed as is. To be sure, say "quote" or "literally" first: "he yelled quote cut that".

## Good to know

- **Your speech and text are sent to the providers you connect.** Don't dictate passwords or secrets, and check each provider's data terms, especially on free plans.
- Providers have usage limits and may charge you, depending on your plan. Each pause uses one speech request.
- If no provider can transcribe and `openai-whisper` is installed (`.venv\Scripts\pip install openai-whisper`), local Whisper takes over. If the clean-up fails, your raw words are put on the clipboard.
- The text updates when you pause, not word by word. English only for now.
- Windows doesn't allow pasting into programs running as administrator.
- Copied text is put back on the clipboard afterwards; copied images and files are not.

## Files

| File | What it does |
| --- | --- |
| `dictationstation.py` | Shortcut, microphone, overlay, key setup and paste |
| `providers.py` | Providers, speech-to-text, spoken edit commands and key storage |

## License

MIT
