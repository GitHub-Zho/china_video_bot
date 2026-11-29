# Local Project Workspace

The Workspace opens the staged editor in a local browser. The existing
`scripts/start_ui.command` still opens the legacy launcher.

Start from the repository root with the project's Python environment.
Gradio, FFmpeg (with libx264), and FFprobe are required to run the demo.

```sh
python -m workspace.app
```

Open `http://127.0.0.1:7861`. Set `FFMPEG_BIN` and `FFPROBE_BIN` to the
working binaries if needed. Use `--port` to choose another local port.
The app binds to loopback and stores new data under `output/workspace`;
`--data-root` sets a different location.

Create a labeled demo and follow the stage rail from Transcript through
Preview. Run and approve Understanding, save and select a Director Control,
run and approve the Edit Plan, build and approve the Timeline, then render
the Preview. The sample's transcription, analysis, and planning are
synthetic. The sample uses the real Timeline compiler and FFmpeg renderer
to generate a playable, silent source-cut MP4.

The project is persistent. Opening it again shows saved revisions and
approval history. Inspecting a version changes the panel only. Save,
Set Active, and Approve are explicit operations. The first successful
stage attempt can populate an empty Active slot. Later attempts create
candidates that you can select.

To open existing staged projects, supply `--real-root PATH` with the
existing root that contains the `runtime`, `artifacts`, and `assets`
repositories. Earlier workflow pins show the stages they support. The
default composition keeps live provider actions unavailable, while review,
Timeline, and Preview use existing stored artifacts. Archive and deleted
project behavior follows Runtime. Preview delivery revalidates the exact
selected revision and approval gates for each request, including range
requests.

Creating a new real project directly from an arbitrary local upload or
Bilibili URL is the next source-acquisition increment. Final export,
publishing, and free-form Timeline editing remain separate.

## Local acceptance

The browser demo rendered a 4-second, 640 × 360 MP4. Reloading the
workspace reopened the project and its preview. Selecting a different
Plan revision hid the previous player; reselecting the approved
original Plan restored it. The regression suite passed 417 tests with
local FFmpeg and FFprobe. No live source or provider was used.
