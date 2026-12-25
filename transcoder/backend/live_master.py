"""The live master playlist as published: FFmpeg's own, completed with what its HLS muxer does
not write: FRAME-RATE on every variant (3 decimals, as in VOD) and the caption name."""
import re
from typing import Dict, Optional

import live_captions

_FRAME_RATE = re.compile(r",?FRAME-RATE=[^,]*")


def complete(text: str, rungs: Dict[str, float], caption_name: Optional[str] = None,
             subtitles: Optional[dict] = None) -> str:
    """`rungs`: variant playlist name (live_<rendition>.m3u8) -> frames per second."""
    lines = text.splitlines()
    out = []
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            uri = next((x.strip() for x in lines[i + 1:] if x.strip() and not x.startswith("#")), "")
            fps = rungs.get(uri)
            if fps:
                line = f"{_FRAME_RATE.sub('', line)},FRAME-RATE={float(fps):.3f}"
        out.append(line)
    done = "\n".join(out) + ("\n" if text.endswith("\n") else "")
    if subtitles:
        from live_subtitles import in_master
        done = in_master(done, subtitles)
    return live_captions.name_in_master(done, caption_name) if caption_name else done
