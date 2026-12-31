# 2026-12-25: removing discards that constants show cannot happen

Tried on Game A's heavy picture (`profiles/game-a/bench_heavy.json`, about 2,090 draws); nothing could be removed, and the code is deleted.

- Idea (inferred): `discard` in a pixel shader gets in the way of early depth rejection. If the condition depends only on constants and is false for most draws, a version without `discard` could be used. 3,912 of the 6,982 pixel shaders have `discard`.
- Method: captured the pixel shader constant buffers of every draw in a frame and ran interval analysis on the MSL offline (texture samples taken as 0 to 1) to decide whether each draw could discard.
- Result (measured, `h19-cap`): all 470 draws with `discard` could discard; not one could be switched. The constants themselves show alpha thresholds of 0.275 to 0.706, real cut-out textures. In the G-buffer 847 of 1,046 draws (1,951 of 2,537 thousand primitives) already use shaders without `discard`: the engine has separated them.
- Lesson: the top shader of the still picture has `discard`, that of the heavy picture does not. Capturing the constants first saved changing the shader pipeline.
