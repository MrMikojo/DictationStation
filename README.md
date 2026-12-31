# DictationStation

Dictation for Windows that listens to your edits. Double-tap **right Alt** in any app, speak, and double-tap again to insert the text at your cursor.

Say *"Email the team on Friday. Cut that. Email the team on Monday add a comma here after lunch"* and you get:

> Email the team on Monday, after lunch.

![Speaking a sentence, saying "cut that", and watching the text correct itself](docs/demo.gif)

## Setup

1. **[Download DictationStation for Windows](https://github.com/MrMikojo/DictationStation/releases/latest/download/DictationStation-Setup.exe)** and double-click it. It installs and opens by itself. No Python and no admin rights needed.
2. Windows may say "Windows protected your PC", because the installer isn't signed with a paid certificate. If you're happy to run it, click **More info**, then **Run anyway**. The code is all here, and [GitHub builds the installer](.github/workflows/installer.yml) from it.
3. Click the round **API** button, pick a provider, paste your key and press **Add**.
4. Close that window and **Voice Setup** opens: pick your mic and read three short texts aloud. They set the level for your normal and quiet voice, and let you try the commands. On the **Extra** page, list people, places and phrases you say often, and the AI writes a text with them for you to read, so it learns how you say them. You can skip or redo any of it.

| Provider | Cost | Get a key |
| --- | --- | --- |
| Groq (fastest) | Free plan, or paid | [console.groq.com/keys](https://console.groq.com/keys) |
| OpenAI | Paid | [platform.openai.com/api-keys](https://platform.openai.com/api-keys) |
| Gemini | Free plan, or paid | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) |

**One is enough.** If you add more, the next one takes over when one fails, in the order above.

<img src="docs/providers.png" width="400" alt="Add API Provider window with a dropdown, a key box and two connected providers">

The circle shows the status: grey is no key, green is ready, amber needs a look, red means nothing works.

Keys are stored in Windows Credential Manager, not in a file. You can also set `GROQ_API_KEY`, `OPENAI_API_KEY` or `GEMINI_API_KEY`. If you use OpenCode, a link can copy a key you already have there. The mic level, your dictionary and your corrections are saved in `.dictationstation` in your Windows user folder, so they survive updates; recordings aren't.

To update, download and run the installer again; your settings stay. To uninstall, use Windows **Settings > Apps**. Press **Remove** next to your keys in the app first if you want those gone too.

### Voice Setup

<img src="docs/voice-setup.png" width="480" alt="Voice Setup, step 1 of 3, with a short text to read aloud">

<img src="docs/extra.png" width="480" alt="The Extra page, with lists of people and places">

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
- Providers have usage limits and may charge you, depending on your plan. A dictation uses about one speech request per 5 to 10 seconds. When few are left, the app switches to saving mode: it sends longer pieces, so the text shows up later. For heavy use, add a second provider or a paid plan.
- If the clean-up fails, your raw words are put on the clipboard.
- A moving wave shows it hears you. Once there is text, a slim one stays below it.
- The text updates when you pause, not word by word. English only for now.
- Forgot to click a text box first? The text waits at the top of the screen. Click where you want it, or press Esc to discard it. After 30 seconds it goes to the clipboard. Double-tapping right Alt instead drops it and starts a new dictation.
- Windows doesn't allow pasting into programs running as administrator.
- Your dictation is wiped from the clipboard about 3 seconds after it's pasted. Text you had copied is put back; copied images and files are not.
- Nothing heard? The mic may be muted. Many headsets mute when the mic arm is up. Open **Voice setup** to see or change which mic is used.

## Files

| File | What it does |
| --- | --- |
| `dictationstation.py` | Shortcut, microphone, windows and paste |
| `voice.py` | Mic level, your dictionary and your corrections |
| `providers.py` | Providers, speech-to-text, spoken edit commands and key storage |
| `focus.py` | Tells whether a text box is selected |
| `installer.iss`, `.github/workflows/installer.yml` | Build and test the installer |

## Run from source

Install [Python 3.10 or newer](https://www.python.org/downloads/), get the code with **Code > Download ZIP**, and double-click `DictationStation.bat`. The first run installs what it needs into a `.venv` folder.

If no provider can transcribe and `openai-whisper` is installed (`.venv\Scripts\pip install openai-whisper`), local Whisper takes over. The downloaded app doesn't include this.

## License

MIT
