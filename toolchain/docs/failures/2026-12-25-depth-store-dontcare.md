# Not storing depth attachments that are only tested: no gain, removed

- Goal: less attachment traffic per frame. About 10 of Game A's passes per frame open depth with Load, only test it, and still Store the same contents at the end, nominally 90 to 130 MB (statistics line `depth stored unwritten`).
- Method: create the encoder with `MTLStoreActionUnknown` for depth and stencil, and use `setDepthStoreAction:MTLStoreActionDontCare` at the end of a pass that did not write them.
- Result (measured, o64, still picture, four alternating runs, window 110 to 166 s): on 56.49, off 55.52, on 55.13, off 54.86 fps. The runs get slower one after another; without that trend the difference is about 0.1 fps, below the run-to-run noise, and GPU time says the same. Looking at the first two runs only would suggest a 1.7% gain.
- Why it does not help (inferred): the nominal bytes count the whole attachment. Tiles no primitive covers are mostly not moved, and depth is losslessly compressed, so far less is saved than the statistics say. In the same data a single-draw pass that nominally moves 27 MB takes only 0.01 ms (`m14-seq`, `X2_GPU_PASS_SEQUENCE=1`). `per frame attachment MB` is therefore only an upper bound.
- Another cost: Metal leaves an attachment undefined after DontCare, and later passes still read it, so this relied on what the hardware happens to do.
- Conclusion: the code is removed; do not retry.

## Rejected at the same time: merging the decal pass into the G-buffer pass

- Idea: the decal pass and the G-buffer pass before it use the same targets in rotated order; `setColorAttachmentMap:` could merge them and save one Store/Load of five targets and depth.
- Not possible: the decal pixel shaders read depth and normals at the screen position (`t4`, `t13`, visible in the disassembly), and both come from the G-buffer just drawn (inferred: exactly two whole copies break the pass each frame, statistics line `pass breaks per frame by line`). The copies must follow the end of the G-buffer pass, so the two passes must stay apart.
- The decal pass itself takes about 0.3 to 0.5 ms (measured, `n1-pp`, `m14-seq`), so the possible gain is small too.

Found in: Game A (2026-12-25).
