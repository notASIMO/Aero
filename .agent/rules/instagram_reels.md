---
trigger: always_on
description: Inspect Instagram Reel or post URLs visually and audibly via fetch_reel.py before designing or coding Aero features.
---

# Instagram Reel & Post Inspection Protocol

Whenever the user shares an `instagram.com/reel/`, `instagram.com/reels/`, `instagram.com/p/`, `instagram.com/tv/`, or `instagr.am/` URL, NEVER guess from the URL text. Immediately run `python .agent/scripts/fetch_reel.py "<URL>"` in the terminal, read `.agent/tmp_reel/transcript.txt`, and open/view all extracted images in `.agent/tmp_reel/frames/` using your file/image inspection tools to analyze the exact UI, animations, latency, and behavior before writing code or specs for Aero.
