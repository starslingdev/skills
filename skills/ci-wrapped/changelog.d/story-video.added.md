- **2026-12-17** — ci-wrapped hands the person's agent a 9:16 video of the story and the card in
  both themes (#594). The page's `?video=1` mode plays the story without its intro and StarSling
  slide, full frame, 2.5 seconds a screen; SKILL.md says how to record it and the cards with the
  machine's own browser and ffmpeg, beside the page, named for the owner and the day.
- **2026-12-17** — The video is 4:5 (1080x1350, X's uncropped size) by default, padded off every
  edge, with the card held 5 seconds; `&fmt=9x16` keeps the 9:16 cut. The card has a "Save image" button beside "Copy as image" (#594).
- **2026-12-17** — The video runs on the page's own clock (`window.ciWrappedVideo.step`), so every
  screen holds its full time and every count-up lands, however slow the screenshots; a count-up's
  first frame shows its starting 0 (#594).
- **2026-12-17** — "Save image" names its file for the owner, year and theme; the video and card
  names carry the minute they were made; the story's
  card screen keeps the card's own POWER LEVEL size (#594).
- **2026-12-17** — A saved or copied card's backdrop is light behind the bright card, and in the
  video each screen's headline is in within half a second (#594).
- **2026-12-17** — The video and the card images are made only when the person asks for them;
  the CLI prints their paths with `--video` (#594).
