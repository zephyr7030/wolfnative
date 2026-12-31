# 2026-11-17 Committing command buffers in segments (X2_COMMIT_DRAWS)

- Idea: most of a frame's draws are committed only at Present, so the GPU starts only after the CPU finishes replaying; committing at a pass boundary every N draws would let the GPU start early.
- Implementation: `commit_draws()` / `X2_SYNC_SPLIT` in `graphics/x2_metal.m` (off by default).
- Result (measured, same Game A save, `build/game-a/bench/t10c-pp` / `t10c-pp-c100`, with `X2_GPU_PASS_PROFILE=1`): without segments 26.25 fps, GPU busy 18.75 ms, idle bubbles 1.72 ms; committing every 100 draws 19.71 fps, GPU busy 18.74 ms, idle bubbles 14.01 ms, replay 17.9 -> 22.4 ms.
- Why (inferred): the GPU was busy only about half the time and was not waiting for whole-frame commits; the extra commits made the GPU idle repeatedly between command buffers, and the replay thread paid the extra commit overhead.
- Conclusion: keep it off. The switch stays for comparison.

## 2026-12-25 retest (after the display bottleneck was removed and the frame-producing threads got fixed priority)

- Reason: with a separate presentation thread, the per-frame timeline shows the GPU idle for about 3.9 ms a frame, which looks like waiting for the CPU to submit.
- Result (measured, Game A's open area, `n27-split150` against `n24-rr`/`n26-rr`): standing 49.3 → 47.7 fps, panning 50.8 → 50.5 fps; real GPU busy time 17.5 → 15.7 ms, idle 3.9 → 5.4 ms. The part started early finishes and then waits again; the total does not get shorter.
- Explanation (inferred): the main thread sets the frame length (18.7 ms busy per frame, 20.3 ms frame), so starting the GPU early only moves the idle time and costs extra submits. The conclusion stands; it stays off.
