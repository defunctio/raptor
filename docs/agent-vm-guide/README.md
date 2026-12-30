# RAPTOR VM walkthrough · protocol v2 archive

This is a historical, offline snapshot of the guide for commit [abc50f3](https://github.com/defunctio/raptor/commit/abc50f3495a4a0b2a1defa3e2ce5cab5c4b4a164). The VM runtime at the base of this archive uses **protocol v4**. For current installation and acceptance checks use [the VM operator guide](../agent-vm.md). The [roadmap](https://github.com/defunctio/raptor/issues/5) tracks a [guide refresh](https://github.com/defunctio/raptor/issues/11).

Open `index.html` in a browser. The illustrations, sample data, icons and fonts are embedded. The lab simulates decisions locally. External links open the fork on GitHub. This page contains no live telemetry.

## Rebuild

Use Node.js 24 from this directory. The original build used the following package versions.

```sh
npm install --no-save --no-package-lock sharp@0.35.5 lucide@1.8.0 playwright@1.62.1
node build.cjs
```

The HTML, style and interaction sources are in `src/`. The build embeds the supplied font licenses and the Lucide license. The original Blender scene generator and render are in `art/`. The included render is sufficient to rebuild the page. To regenerate the render separately, run `blender -b -t 2 -P art/agent.py` in a fresh Blender process.

## Browser checks

The original browser tests use a local Chromium installation at `/usr/bin/chromium` in an isolated Linux test environment. Run `node qa/server.cjs` in one terminal and the checks below in a second terminal from the same directory. The test server serves only the standalone page on loopback. Stop it after the checks.

```sh
node qa/check.cjs
node qa/play.cjs
```

The checks cover the walkthrough, inspector, simulated decisions, protocol examples, keyboard navigation and narrow screens. Generated screenshots and logs are excluded from the archive.
