# 2026-12-25: telling the system a frame's deadline with a work interval (os_workgroup)

- Idea: the system picks core and frequency from how busy a thread is and does not know that a frame is late. `AudioWorkIntervalCreate` is the only public API that creates a work interval. The two frame-producing threads joined one, and Present marked each frame's start, deadline (16.67 ms) and end, to see whether the system would raise the frequency.
- Result (measured, Game A's open area, `n30-wi` against `n27-split150` with the same configuration): creating and joining worked, but standing 47.7 → 47.8 fps, panning 50.5 → 50.5 fps, main thread frequency 1.66 → 1.69 GHz, same kind of core.
- Explanation (inferred): the limit is the power budget of the whole device, not a scheduler that does not know the deadline. The code is removed.
- Retested in the same batch: asynchronous replay (`X2_ASYNC_REPLAY=1`, the replay thread also at fixed priority, `n31-async`) gives 47.5 standing and 49.9 fps panning; still no gain, stays off by default.
