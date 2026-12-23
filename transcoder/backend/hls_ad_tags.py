"""HLS ad-marker lines for one break, in the styles MediaTailor and common packagers read.

Styles (any combination):
  cue          #EXT-X-CUE-OUT / #EXT-X-CUE-OUT-CONT / #EXT-X-CUE-IN
  oatcls       #EXT-OATCLS-SCTE35:<base64>            (before CUE-OUT and CUE-IN)
  daterange    #EXT-X-DATERANGE with SCTE35-OUT / SCTE35-IN (needs program date time)
  scte35       #EXT-X-SCTE35:CUE="<base64>",CUE-OUT=YES|CONT, CUE-IN=YES
  splicepoint  #EXT-X-SPLICEPOINT-SCTE35:<base64>     (time_signal 0x34 / 0x35)
  asset        #EXT-X-ASSET:<key=value,...>           (URL-encoded values)

Lines are placed before the EXTINF of the segment they belong to: the OUT lines on the
first segment of the break, CONT on each following one, IN on the first segment after it.
"""
from typing import Dict, List, Optional
from urllib.parse import quote

STYLES = ("cue", "oatcls", "daterange", "scte35", "splicepoint", "asset")
DEFAULT_STYLES = ("cue", "oatcls")
CUE_OUT_FORMATS = ("duration", "plain")          # CUE-OUT:DURATION=30.000 | CUE-OUT:30.000
CONT_FORMATS = ("full", "no_scte35", "none")     # ElapsedTime,Duration[,SCTE35] | none


def _num(v: float) -> str:
    return f"{float(v):.3f}"


def asset_line(pairs: Dict[str, str]) -> Optional[str]:
    if not pairs:
        return None
    body = ",".join(f"{k}={quote(str(v), safe='')}" for k, v in pairs.items() if k)
    return f"#EXT-X-ASSET:{body}" if body else None


def out_lines(styles, *, event_id: int, duration: Optional[float], scte_b64: str, scte_hex: str,
              splice_b64: Optional[str] = None, pdt: Optional[str] = None, asset: Optional[dict] = None,
              cue_out_format: str = "duration", raw: Optional[dict] = None) -> List[str]:
    """`raw`: the input's own text for {"asset", "duration"}, written back as it came."""
    s, raw = set(styles), raw or {}
    lines: List[str] = []
    if "daterange" in s:
        attrs = [f'ID="splice-{event_id}"', f'START-DATE="{pdt or ""}"']
        if duration:
            attrs.append(f"PLANNED-DURATION={_num(duration)}")
        attrs.append(f"SCTE35-OUT={scte_hex}")
        lines.append("#EXT-X-DATERANGE:" + ",".join(attrs))
    if "oatcls" in s:
        lines.append(f"#EXT-OATCLS-SCTE35:{scte_b64}")
    if "asset" in s:
        a = f"#EXT-X-ASSET:{raw['asset']}" if raw.get("asset") else asset_line(asset or {})
        if a:
            lines.append(a)
    if "cue" in s:
        if duration is None:
            lines.append("#EXT-X-CUE-OUT")
        elif cue_out_format == "plain":
            lines.append(f"#EXT-X-CUE-OUT:{raw.get('duration') or _num(duration)}")
        else:
            lines.append(f"#EXT-X-CUE-OUT:DURATION={raw.get('duration') or _num(duration)}")
    if "scte35" in s:
        lines.append(f'#EXT-X-SCTE35:CUE="{scte_b64}",ID="{event_id}",CUE-OUT=YES'
                     + (f",DURATION={_num(duration)}" if duration else ""))
    if "splicepoint" in s and splice_b64:
        lines.append(f"#EXT-X-SPLICEPOINT-SCTE35:{splice_b64}")
    return lines


def cont_lines(styles, *, event_id: int, elapsed: float, duration: Optional[float], scte_b64: str,
               cont_format: str = "full", raw: Optional[dict] = None) -> List[str]:
    s, raw = set(styles), raw or {}
    lines: List[str] = []
    if "cue" in s and cont_format != "none":
        parts = [f"ElapsedTime={elapsed:.6f}" if raw else f"ElapsedTime={_num(elapsed)}"]
        if duration is not None:
            parts.append(f"Duration={raw.get('duration') or _num(duration)}")
        if cont_format == "full":
            parts.append(f"SCTE35={scte_b64}")
        lines.append("#EXT-X-CUE-OUT-CONT:" + ",".join(parts))
    if "scte35" in s:
        lines.append(f'#EXT-X-SCTE35:CUE="{scte_b64}",ID="{event_id}",CUE-OUT=CONT,'
                     f"ELAPSED={_num(elapsed)}" + (f",DURATION={_num(duration)}" if duration else ""))
    return lines


def in_lines(styles, *, event_id: int, scte_b64: Optional[str], scte_hex: Optional[str],
             splice_b64: Optional[str] = None, out_pdt: Optional[str] = None, pdt: Optional[str] = None,
             actual_duration: Optional[float] = None) -> List[str]:
    s = set(styles)
    lines: List[str] = []
    if "daterange" in s:
        attrs = [f'ID="splice-{event_id}"', f'START-DATE="{out_pdt or ""}"']
        if pdt:
            attrs.append(f'END-DATE="{pdt}"')
        if actual_duration is not None:
            attrs.append(f"DURATION={_num(actual_duration)}")
        if scte_hex:
            attrs.append(f"SCTE35-IN={scte_hex}")
        lines.append("#EXT-X-DATERANGE:" + ",".join(attrs))
    if "oatcls" in s and scte_b64:
        lines.append(f"#EXT-OATCLS-SCTE35:{scte_b64}")
    if "cue" in s:
        lines.append("#EXT-X-CUE-IN")
    if "scte35" in s and scte_b64:
        lines.append(f'#EXT-X-SCTE35:CUE="{scte_b64}",ID="{event_id}",CUE-IN=YES')
    if "splicepoint" in s and splice_b64:
        lines.append(f"#EXT-X-SPLICEPOINT-SCTE35:{splice_b64}")
    return lines
