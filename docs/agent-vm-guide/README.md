# RAPTOR VM walkthrough · protocol v4

Open [index.html](index.html) in a browser after checking out the fork.
All fonts, icons, illustrations, styles and scripts are embedded. The lab
runs synthetic examples locally. It never launches a VM, requests a key or
contacts a provider. Only an explicit click on a source or issue link opens
GitHub. Use [the operator guide](../agent-vm.md) for installation and checks.
For real jobs, use the separate [local VM activity viewer](../agent-vm-dashboard.md).
The walkthrough never reads host activity.

The walkthrough describes the [reviewed merge](https://github.com/defunctio/raptor/commit/f8368fd451cd6d2b96af4aa4b91c6ab3d1596b1e).
The build tab separates its recorded results from [follow-up guest checks](https://github.com/defunctio/raptor/issues/6)
and live acceptance. Neither the timings nor the decisions in the lab
measure the viewer's computer. The design and art come from the
[archived guide](https://github.com/defunctio/raptor/tree/e580a6c1525a6f287b9103696c22e0388659a60e/docs/agent-vm-guide).

## Check the runtime and rebuild

Use the project Python environment and a full local checkout containing
the pinned revision. Run the following from the repository root.

```sh
.venv/bin/python -I -B docs/agent-vm-guide/qa/drift.py
cd docs/agent-vm-guide
npm install --no-save --no-package-lock sharp@0.35.5 lucide@1.8.0 playwright@1.62.1
node build.cjs --check
```

The build uses Node.js 24. Install dependencies once on a trusted machine.
The drift check derives the version, limits, launch settings and example
frame headers from the runtime. It verifies source paths at the pinned
commit and compares the protocol and transfer modules byte for byte.
When advancing the pin, review changes to the explanations and examples,
update `REVISION` in `qa/drift.py`, run that script with `--write` to
refresh `src/runtime.json`, then run `node build.cjs` here. Review the
source changes and regenerate the standalone page before committing both.

The builder embeds the supplied font licenses and the Lucide license.
The original Blender scene and render are in `art/`. A rebuild uses
the existing render.

## Browser checks

Run these from this directory in a disposable Linux test environment with
Chromium at `/usr/bin/chromium`. The tests use Playwright's offline mode,
serve the standalone file from memory and fail on additional requests.
No test server is needed.

```sh
node qa/check.cjs
node qa/play.cjs
```

The suite covers navigation in both directions, browser history, keyboard
controls, reduced motion, automatic playback, replay, the inspector, the
42 simulated outcomes and layouts from 320 to 1600 pixels wide.
Screenshots and logs stay local. For optional manual screenshots only,
run `node qa/server.cjs` on loopback and use `node qa/shot.cjs` in a
second terminal. Stop the server afterwards.
