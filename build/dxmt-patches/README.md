# Madeira's DXMT patches

Changes to DXMT (the `dxmt` submodule) that live in this repository until
they are in DXMT's own repository. `apply.sh` applies them, in file-name
order, to the `dxmt` working tree before `build/dxmt-ios/build.sh` (the
native Direct3D 9 frontend in `libdxmt_combined.a`),
`build/wine-i386/build.sh` (the 32-bit DLLs) and
`build/windows-runtime/build.sh` (the 64-bit DLLs) build DXMT; it skips a
patch that is already applied, and `apply.sh --revert` takes them out. The
`dxmt` submodule pin does not change.

| Patch | What it fixes |
|---|---|
| `0001-d3d9-index-range-per-draw.patch` | A 32-bit Direct3D 9 indexed draw copies only the index bytes it reads, instead of the whole index buffer before every draw after a lock (Call of Duty: Black Ops drew at 2 to 20 FPS). `env.MADEIRA_D3D9_INDEX_RANGE = 0` goes back to the whole copy. Checked by `tests/host/check-d3d9-index-range.py` |
| `0002-d3d11-event-query-park.patch` | A Direct3D 11 game that waits for the GPU by polling an event query (Unreal Engine 4's frame-sync wait: Deep Rock Galactic polled 85,000 to 93,000 times a frame and heated the iPhone into throttling) sleeps in 0.1 ms naps once a query has been polled 64 times in a row, until the GPU gets there or 2 ms pass. `env.MADEIRA_D3D11_EVENT_PARK = 0` answers at once again. Checked by `tests/host/check-d3d11-event-park.py` |
| `0003-d3d11-pipeline-archive.patch` | A 64-bit Direct3D 11 game's compiled pipelines are kept between sessions: the first device names a folder (`LOCALAPPDATA\Madeira\PipelineArchive\d3d11-<program>-<hash>`) for winemetal's Metal binary archives, which only madeira-d3d12 named before, so a pipeline Metal's own cache lost no longer compiles again while its first draw waits (Deep Rock Galactic stalled 0.1 to 0.7 s at a time early in a mission). madeira.cfg `d3d11-pso-archive = 0` goes back to Metal's cache only; a game with `pso-archive = 1` keeps madeira-d3d12's folder. Checked by `tests/host/check-d3d11-pso-archive.py` |
| `0004-metal-lossy-textures.patch` | Textures a game only draws into or samples (8-bit color and RGBA16Float, private storage, no shader writes or views in another format, 64x64 and up) are made with Metal's lossy compression on Apple8+ GPUs, at half their size, for every Direct3D 9/10/11 game (winemetal's `MTLDevice_newTexture`). A texture Metal refuses lossy is made as before and lossy stays off for the session. `env.MADEIRA_METAL_LOSSY = 0` turns it off; `[metal-lossy]` lines give Metal's own saved size. Checked by `tests/host/check-metal-lossy.py` |
| `0005-d3d11-mip-drop.patch` | A large Direct3D 11 texture a game only samples (1024x1024 and up, BC, whether the GPU samples it as the A18 does or decodes it, or 8-bit color, bound as a shader resource only, one slice, no misc flags) is made without its most detailed level while memory is tight: half the width and height, one level fewer, about 75% less memory (Deep Rock Galactic reached 4.4 GB of the iPhone's ~6.1 GB in a mission). GetDesc still reports the game's size; mip m is Metal level m-1 in initial data, UpdateSubresource, copies (a level either texture lacks is never read or written), SRVs and resolves, and sampling steps past a level a copy could not fill instead of reading it black (only decoded BC refills it; native BC and 8-bit textures keep the resolution they had). `env.MADEIRA_D3D11_MIP_DROP`: auto (default, while winemetal's headroom is under `env.MADEIRA_D3D11_MIP_DROP_MB`, 1536), 1 always, 0 never; `[mip-drop]` lines give the MB saved. Checked by `tests/host/check-d3d11-mip-drop.py` |
| `0006-d3d12-evict-purgeable.patch` | MadeiraCtl ops 30 (purgeable state of an MTLResource/MTLHeap) and 31 (a staging buffer over a preallocated unlinked tmp file) for madeira-d3d12's Evict/MakeResident; without it everything stays resident. |

A patch must apply on the current `dxmt` pin. When the pin moves, rebase the
patches onto it (or drop a patch the new pin already covers).
