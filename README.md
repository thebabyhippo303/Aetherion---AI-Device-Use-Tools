# Aetherion

![Aetherion: a golden armillary sphere above the Earth](assets/aetherion-banner.png)

Tools that let a multimodal model see and drive a real computer or Android device: screenshots, short H.264 clips for
models that accept video, on-screen text and controls, mouse, keyboard, touch and gamepads. Each driver is an MCP
server, so any MCP client can use it.

| Folder | What it is |
|---|---|
| [`linux/`](linux/) | Desktop driver for GNOME on Wayland |
| [`windows/`](windows/) | Desktop driver for Windows, built on the machine with the C# compiler Windows ships |
| [`android/`](android/) | Device driver for phones, handhelds and the emulator, over `adb` |
| [`runner/`](runner/) | Drives any of them with a model behind an OpenAI-compatible endpoint, hosted or local |
| `common/` | The disk ring for pictures and clips that the drivers share |

Each folder's README has its requirements, setup and limits. The ring buffers are described in
[`linux/RING-BUFFERS.md`](linux/RING-BUFFERS.md).

The technical paper: [PDF](paper/Aetherion_Technical_Paper.pdf) · [Markdown](paper/Aetherion_Technical_Paper.md).

## Use it responsibly

The drivers act with your mouse, keyboard and touch screen, inside your own signed-in sessions. Use them on machines and
accounts you are allowed to automate. They contain nothing for passing CAPTCHAs or bot checks.

Read all documentation extensively before using and understand the risks.

Discuss and confer with your LLM. Much of how this was developed was by having them do tasks and asking them what would make it easier for them. 

This is the paper and experiments that hardened the tooling and established prior art: https://github.com/thebabyhippo303/musuhi

## Licence

GNU Affero General Public License v3.0 only, or a commercial licence: see [`LICENSING.md`](LICENSING.md). Outside
contributions need a signed [`CLA.md`](CLA.md).
