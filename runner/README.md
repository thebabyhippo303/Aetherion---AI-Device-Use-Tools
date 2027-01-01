<!-- Copyright (c) 2026-2027 The Nimbus Project. -->
<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# Aetherion runner

Lets a multimodal model behind an OpenAI-compatible chat-completions endpoint drive a computer through the MCP drivers of
this repository. The runner starts the driver, offers its tools to the model as function tools, runs each call the model
makes, hands back the text and pictures, and stops at the model's final answer or at a step limit. The model has to
support tool calls and picture input.

Licensed under **AGPL-3.0-only**, with a commercial licence on request: see `../LICENSE` and `../LICENSING.md`.

## Requirements

- Python 3, standard library only.
- `ffmpeg` where the runner runs, to turn video clips into frames (not needed with `--video`).
- Whatever the chosen driver needs: see its README.

## Run

```bash
python3 runner/runner.py --endpoint http://localhost:8000/v1 --model MODEL \
  --task "Open the settings and tell me the version number" -- python3 android/server.py
```

Everything after `--` is the command that starts the driver, as an MCP server on stdio:

| To drive | Driver command |
|---|---|
| An Android device or emulator | `python3 android/server.py` |
| This Linux desktop | `python3 linux/server.py` (set up first, see `../linux/README.md`) |
| A Linux desktop over SSH | `linux/remote.sh user@host` |
| A Windows desktop over SSH | `python3 windows/remote.py user@host` (set up first, see `../windows/README.md`) |

The final answer is printed on stdout. Each tool call, with any text the model wrote before it, goes to stderr.

To see the tools a driver has, without any model:

```bash
python3 runner/runner.py --list-tools -- python3 android/server.py
```

## Endpoints

`--endpoint` is the base URL (the runner adds `/chat/completions`) or the full URL. `--model` is sent as given. The flags
of the servers below are theirs and can change; their own documentation has the last word.

**vLLM.** Start it with tool calling on: `--enable-auto-tool-choice --tool-call-parser PARSER`, where `PARSER` fits the
model. If it limits media per prompt, allow at least `--keep-images` pictures and one video
(`--limit-mm-per-prompt '{"image": 4, "video": 1}'`).

```bash
python3 runner/runner.py --endpoint http://localhost:8000/v1 --model MODEL --video --task "..." -- python3 android/server.py
```

Leave `--video` out for a model that takes no video.

**llama.cpp server.** Start `llama-server` with the model, its multimodal projector and `--jinja` (for tool calls), for
example `llama-server -m model.gguf --mmproj mmproj.gguf --jinja`. The endpoint is then `http://localhost:8080/v1`. Use
`--video` only if that build and model accept a `video_url` part.

**Ollama.** The endpoint is `http://localhost:11434/v1`. The model needs both the tools and the vision capability
(`ollama show MODEL`). Leave `--video` out. Set the context length high enough: Ollama's default can be 4k tokens, which
a driver's tool list alone can fill (`OLLAMA_CONTEXT_LENGTH=64000 ollama serve`).

**A hosted endpoint.** Put the key in an environment variable; there is no option that takes the key itself.

```bash
read -rs AETHERION_API_KEY && export AETHERION_API_KEY
python3 runner/runner.py --endpoint https://provider.example/v1 --model MODEL --task "..." -- python3 android/server.py
```

The key comes from `AETHERION_API_KEY`, or from the variable named by `--api-key-env`. It is sent only as a `Bearer`
header to the endpoint, is left out of the driver's environment, and is blanked out of what the runner prints. Redirects
are not followed. Everything the tools return, pictures of the screen included, is sent to that provider.

## Options

| Option | Default | What it does |
|---|---|---|
| `--endpoint`, `--model`, `--task` | | Required (except with `--list-tools`) |
| `--max-steps` | 50 | Most requests to the model. If the last reply still asks for tools, they are not run |
| `--tools` | all | Offer only these tools: names or patterns such as `pad*`, comma separated |
| `--exclude-tools` | none | Do not offer these tools |
| `--list-tools` | | Print the tools that would be offered and exit |
| `--keep-images` | 4 | Newest pictures kept in the history |
| `--video` | off | Send clips as video |
| `--clip-frames` | 4 | Frames taken from a clip without `--video` (never more than `--keep-images`) |
| `--max-text` | 20000 | Most characters of one tool result's text |
| `--system` | built in | Replace the system prompt; `''` sends none |
| `--api-key-env` | `AETHERION_API_KEY` | Environment variable that holds the key |
| `--extra-body` | `{}` | JSON object of further request fields, for example `'{"max_tokens": 2048, "temperature": 0}'` |
| `--request-timeout` | 600 | Seconds to wait on the endpoint |
| `--tool-timeout` | 900 | Seconds for one tool call; the run ends if it passes |

A name or pattern that matches no tool is an error. Some endpoints cap the number of tools, and every request carries all
the offered definitions: about 25,000 characters for the Android driver and about 90,000 for a desktop driver. Narrow the
list to what the task needs:

```bash
--tools device_screenshot,tap,swipe,type_text,press_key,open_app                       # Android
--tools list_windows,attach_window,app_screenshot,app_click,type_text,press_key,scroll  # desktop
```

A call to a tool that was not offered is answered with an error and never reaches the driver.

## Pictures and video

- A `tool` message carries text only in this API. Pictures returned by tools are sent as `image_url` data URIs in a
  `user` message that follows the tool messages of that reply.
- Only the newest `--keep-images` pictures stay in the history. Older ones are replaced by a short note. This also applies
  when one reply's tool calls return more pictures than that.
- A video clip (`live_clip`, or the `clip` argument of some desktop tools) with `--video` is sent as a `video_url` data
  URI, the form vLLM takes. Only the newest clip stays in the history.
- Without `--video`, `ffmpeg` takes `--clip-frames` frames spread evenly from the first to the last, and they are sent as
  pictures.
- The clip is taken from the bytes in the driver's reply, or read from the file the driver names. The SSH commands above
  bring it to this machine. With another relay, a clip that is only on the far machine is reported to the model as not
  attached.
- The Android driver has no video clips.

## Stopping

Ctrl+C, SIGTERM or SIGHUP stops the run. If the model used the pad tools (`pad`, `start_pad_job`, `pads`), the runner first
asks the driver to release or stop them; this also happens after a normal finish. It then closes the driver's input. A
driver that was in the middle of a call also gets SIGINT, and one that does not exit is terminated, then killed. Over SSH,
a call already running on the far machine may still finish there.

| Exit status | Meaning |
|---|---|
| 0 | Final answer |
| 1 | The driver or the endpoint failed |
| 2 | Bad usage |
| 3 | Step limit reached without a final answer |
| 130 | Interrupted |

## Limits

- There is no confirmation step. The model can do whatever the offered tools can do. Use `--tools` or `--exclude-tools`
  to narrow that, and watch the machine.
- Old tool text is not removed from the history, so it grows with every step.
- Replies are not streamed. HTTP 429, 502, 503 and 504 are tried three times in all; other errors end the run.
- The endpoint has to return tool calls in `tool_calls`. A server without a tool-call parser may write a call as plain
  text, which the runner takes as the final answer.
- An endpoint whose chat template refuses a `user` message right after `tool` messages fails once a tool returns a picture.
- The driver runs in its own session, so its command cannot prompt on the terminal. Use SSH key login.
- Only MCP tools over stdio are used; no resources or prompts.
- On Windows as the runner's own host, ending the driver does not signal the processes it started.

## Tests

No model, device or desktop is needed, and no input is sent. They need a Unix system.

```bash
cd runner
python3 -B -m unittest discover -p 'test_*.py'
```

The runner is run as a program against a local HTTP server that plays the model. The driver is either the Android server
of this repository (its handshake, its tool list and the one tool that reads the picture cache; it needs Pillow and NumPy)
or `fake_driver.py`, a stand-in that returns made-up pictures and clips. The frame test is skipped without `ffmpeg`.

## A run with an open-weight model

A 9-billion-parameter vision model based on Qwen 3.5 (Q6_K, served by llama.cpp on a 12 GB RTX 5070) was asked to find
the Android version on an Android 13 handheld through the Android driver, with 7 of its tools offered. It attached the
device, opened Settings, scrolled, opened "About handheld console" and answered 13, which the device confirms. It first
swiped outside the picture and recovered once the driver's error named the picture's size. This is one run of one easy
task; it says nothing about harder ones.
