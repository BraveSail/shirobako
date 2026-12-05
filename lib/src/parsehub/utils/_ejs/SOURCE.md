# Vendored yt-dlp EJS solver

The two unchanged JS bundles come from [upstream CI run 47451961344](https://github.com/yt-dlp/ejs/actions/runs/47451961344), verified commit `5af8de3bb853104ef77f0718d3f08cd75e7735f6`. It includes [TCL support](https://github.com/yt-dlp/ejs/pull/77), which is not in the `0.8.0` wheel. Use the package resources at runtime: no GitHub lookup, package installation or remote component download is required. Update both files together when a release supersedes this snapshot.

- `js-bundle` artifact `15902258490` zip: `e1fc5284c81da3fd7b21b2147229d627c57c95fd9c890530e666551db2e16977`.
- `bundle-hashes` artifact `15901883741` confirmed per-file SHA-256:
  - `yt.solver.lib.min.js`: `e6fe4b2737342acc9d89fa5f92d396327f70e4eb440502559dd10698db4eeb92`.
  - `yt.solver.core.min.js`: `0d53402acfb7633a0cef0f7721a4c6afcaf535e69b9929b3735cd91d86b4d304`.

The solver is Unlicense; bundled dependencies retain their notices in the generated library. This only fixes player-script compatibility. It does not change YouTube's separate stream-attestation checks or the application's refusal to return incomplete media.
