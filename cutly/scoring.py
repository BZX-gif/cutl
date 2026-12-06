"""Deterministic editing-decision engine.

Inputs are *signals CUTLY can actually measure* — FFmpeg scene-change
timestamps and per-chunk audio loudness/silence.  The scorer combines
them with duration preferences and penalties into a 0..1 score per
candidate segment, with a human-readable reason for every selection.

It deliberately does NOT claim to recognise kills, headshots, goals or
any other game event: loud audio is treated as "audio activity", never
as proof of a highlight.  Game-specific detectors belong in future
optional modules built on top of this interface.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from .errors import ValidationError


@dataclass(frozen=True)
class StyleConfig:
    id: str
    name: str
    description: str
    target_fraction: float     # fraction of source duration to aim for (0..1)
    target_max_seconds: float | None  # hard cap for short-form styles
    min_clip_seconds: float
    max_clip_seconds: float    # candidates longer than this are split/trimmed
    pad_before: float
    pad_after: float
    min_score: float
    aspect: str                # "16:9" | "9:16" | "source"
    transition_seconds: float
    # weights: scene, audio, duration_fit  (penalties applied separately)
    w_scene: float = 0.45
    w_audio: float = 0.35
    w_duration: float = 0.20
    repetition_penalty: float = 0.15   # per already-selected neighbour similarity
    inactivity_penalty: float = 0.35   # fully silent + static segments


STYLES = {
    "gaming_highlights": StyleConfig(
        id="gaming_highlights", name="Gaming Highlights",
        description="Fast-paced cuts around scene changes and loud/active audio. "
                    "Audio activity is a hint, not proof of a kill — review every clip.",
        target_fraction=0.25, target_max_seconds=None,
        min_clip_seconds=3.0, max_clip_seconds=30.0,
        pad_before=1.5, pad_after=1.0, min_score=0.45,
        aspect="16:9", transition_seconds=0.0,
    ),
    "cinematic": StyleConfig(
        id="cinematic", name="Cinematic Montage",
        description="Longer, calmer segments with gentle cross-fades; quiet moments kept.",
        target_fraction=0.35, target_max_seconds=None,
        min_clip_seconds=4.0, max_clip_seconds=45.0,
        pad_before=0.5, pad_after=0.5, min_score=0.35,
        aspect="16:9", transition_seconds=0.6,
        w_scene=0.30, w_audio=0.30, w_duration=0.40, inactivity_penalty=0.15,
    ),
    "clean_gameplay": StyleConfig(
        id="clean_gameplay", name="Clean Gameplay",
        description="Removes long silences/pauses and dead air; keeps continuous gameplay.",
        target_fraction=0.70, target_max_seconds=None,
        min_clip_seconds=5.0, max_clip_seconds=120.0,
        pad_before=0.5, pad_after=0.5, min_score=0.25,
        aspect="16:9", transition_seconds=0.0,
        w_scene=0.20, w_audio=0.45, w_duration=0.35, inactivity_penalty=0.5,
    ),
    "vertical_short": StyleConfig(
        id="vertical_short", name="Short-Form Vertical",
        description="9:16 output for Shorts/Reels/TikTok from the most active moments.",
        target_fraction=0.10, target_max_seconds=180.0,
        min_clip_seconds=2.0, max_clip_seconds=15.0,
        pad_before=1.0, pad_after=0.5, min_score=0.50,
        aspect="9:16", transition_seconds=0.0,
    ),
    "youtube_full": StyleConfig(
        id="youtube_full", name="Full-Length YouTube",
        description="Keeps almost everything; only long silences and pre/post roll are trimmed.",
        target_fraction=0.95, target_max_seconds=None,
        min_clip_seconds=5.0, max_clip_seconds=600.0,
        pad_before=0.3, pad_after=0.3, min_score=0.10,
        aspect="16:9", transition_seconds=0.0,
        w_scene=0.15, w_audio=0.35, w_duration=0.50, inactivity_penalty=0.2,
    ),
    "custom": StyleConfig(
        id="custom", name="Custom Edit",
        description="Balanced defaults you can fully adjust clip-by-clip in the workspace.",
        target_fraction=0.40, target_max_seconds=None,
        min_clip_seconds=3.0, max_clip_seconds=60.0,
        pad_before=1.0, pad_after=1.0, min_score=0.40,
        aspect="source", transition_seconds=0.0,
    ),
}


@dataclass
class AudioBucket:
    start: float
    end: float
    mean_db: float | None = None     # None => no audio / unmeasured
    max_db: float | None = None
    silent: bool = False

    @property
    def activity(self) -> float:
        """0..1 activity estimate from mean loudness (never 'highlight proof')."""
        if self.mean_db is None or self.silent:
            return 0.0
        # Map -45 dB (near silence) .. -12 dB (loud) onto 0..1
        v = (self.mean_db + 45.0) / 33.0
        return max(0.0, min(1.0, v))


@dataclass
class CandidateSegment:
    start: float
    end: float
    scene_score: float = 0.0    # 0..1 — change intensity at/inside segment
    audio_score: float = 0.0    # 0..1 — mean audio activity
    silent: bool = False

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class Clip:
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    start: float = 0.0
    end: float = 0.0
    score: float = 0.0
    reasons: list = field(default_factory=list)
    enabled: bool = True
    manual: bool = False

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self):
        return {"id": self.id, "start": self.start, "end": self.end,
                "score": self.score, "reasons": list(self.reasons),
                "enabled": self.enabled, "manual": self.manual}

    @classmethod
    def from_dict(cls, d: dict) -> "Clip":
        return cls(
            id=d.get("id") or uuid.uuid4().hex[:12],
            start=float(d.get("start", 0)), end=float(d.get("end", 0)),
            score=float(d.get("score", 0)), reasons=list(d.get("reasons", []) or []),
            enabled=bool(d.get("enabled", True)), manual=bool(d.get("manual", False)),
        )


def _segment_audio(seg_start, seg_end, buckets):
    """Mean activity + silent flag over the buckets overlapping a segment."""
    if not buckets:
        return 0.0, False
    total_w = 0.0
    weighted = 0.0
    silent_w = 0.0
    for b in buckets:
        lo = max(seg_start, b.start)
        hi = min(seg_end, b.end)
        if hi <= lo:
            continue
        w = hi - lo
        total_w += w
        weighted += b.activity * w
        if b.silent:
            silent_w += w
    if total_w == 0:
        return 0.0, False
    return weighted / total_w, (silent_w / total_w) > 0.8


def build_candidates(duration: float, scene_cuts, buckets, style: StyleConfig,
                     scene_intensities=None) -> list:
    """Turn raw signals into candidate segments between scene cuts.

    Short fragments are merged into neighbours; very long stretches are
    left intact here (splitting is a style decision made by the scorer's
    duration fit), except ``youtube_full``/``clean_gameplay`` which keep
    long continuous stretches by design.
    """
    duration = float(duration)
    cuts = sorted({round(float(c), 3) for c in (scene_cuts or [])
                   if 0.0 < float(c) < duration})
    bounds = [0.0] + cuts + [duration]
    raw = []
    intensities = scene_intensities or {}
    for a, b in zip(bounds[:-1], bounds[1:]):
        # scene intensity: strongest cut at either boundary (0..1)
        inten = 0.0
        for t in (a, b):
            if t in intensities:
                inten = max(inten, float(intensities[t]))
        # A boundary that is a cut (not 0/duration) implies visual change.
        if a in cuts or b in cuts:
            inten = max(inten, 0.55)
        raw.append([a, b, inten])
    # Merge fragments shorter than min_clip into the longer neighbour.
    merged = []
    for seg in raw:
        if merged and (seg[1] - seg[0]) < style.min_clip_seconds:
            merged[-1][1] = seg[1]
            merged[-1][2] = max(merged[-1][2], seg[2])
        elif (seg[1] - seg[0]) < style.min_clip_seconds and raw.index(seg) == len(raw) - 1 and merged:
            merged[-1][1] = seg[1]
            merged[-1][2] = max(merged[-1][2], seg[2])
        else:
            merged.append(list(seg))
    # Trailing short fragment merge (handled above for last via index check
    # is fragile with duplicates; do a final pass):
    if len(merged) > 1 and (merged[-1][1] - merged[-1][0]) < style.min_clip_seconds:
        merged[-2][1] = merged[-1][1]
        merged[-2][2] = max(merged[-2][2], merged[-1][2])
        merged.pop()

    candidates = []
    for a, b, inten in merged:
        audio, silent = _segment_audio(a, b, buckets or [])
        candidates.append(CandidateSegment(start=a, end=b, scene_score=inten,
                                           audio_score=audio, silent=silent))
    return candidates


def _duration_fit(seg: CandidateSegment, style: StyleConfig) -> float:
    d = seg.duration
    ideal_lo, ideal_hi = style.min_clip_seconds, style.max_clip_seconds
    if d <= 0:
        return 0.0
    if ideal_lo <= d <= ideal_hi:
        # sweet spot in the middle of the allowed band
        mid = (ideal_lo + ideal_hi) / 2.0
        span = max(1.0, (ideal_hi - ideal_lo) / 2.0)
        return max(0.55, 1.0 - abs(d - mid) / span * 0.45)
    if d < ideal_lo:
        return max(0.0, d / ideal_lo * 0.6)
    # too long: gently penalise (long-form styles have huge max, so ~unaffected)
    over = (d - ideal_hi) / max(1.0, ideal_hi)
    return max(0.15, 1.0 - min(0.85, over))


def score_segment(seg: CandidateSegment, style: StyleConfig, *,
                  user_marked: bool = False, neighbour_selected: bool = False) -> tuple:
    """Deterministic score + reasons.  Pure function — unit tested."""
    reasons = []
    score = (style.w_scene * seg.scene_score
             + style.w_audio * seg.audio_score
             + style.w_duration * _duration_fit(seg, style))
    if seg.scene_score >= 0.55:
        reasons.append("scene change detected nearby")
    if seg.audio_score >= 0.65:
        reasons.append("high audio activity (loud/active section)")
    elif seg.audio_score >= 0.35:
        reasons.append("moderate audio activity")
    if seg.silent:
        score -= style.inactivity_penalty
        reasons.append("mostly silent — penalised as inactive")
    elif seg.scene_score < 0.2 and seg.audio_score < 0.2 and seg.duration > 8:
        score -= style.inactivity_penalty * 0.6
        reasons.append("little visual or audio change — penalised as inactive")
    if neighbour_selected:
        score -= style.repetition_penalty
        reasons.append("similar adjacent material already selected — repetition penalty")
    if user_marked:
        score += 0.35
        reasons.append("user-marked highlight")
    if seg.duration > style.max_clip_seconds:
        reasons.append(f"long segment ({seg.duration:.0f}s) — consider trimming")
    score = max(0.0, min(1.0, score))
    if not reasons:
        reasons.append("balanced scene/audio/duration signals")
    return score, reasons


def validate_timestamp(value, duration: float, *, field_name: str = "timestamp") -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValidationError(f"Invalid {field_name}: {value!r}. Enter a number of seconds.")
    if v < 0 or v > duration:
        raise ValidationError(
            f"{field_name} {v:.2f}s is outside the video (0s–{duration:.2f}s).")
    return v


def sanitize_clips(clips, duration: float, *, sort: bool = True) -> list:
    """Clamp/repair a clip list: in-range, positive length, overlaps
    trimmed.  Raises only when a clip is fundamentally invalid
    (end <= start after clamping).

    ``sort=True`` returns clips in timeline order (used for automatic
    selections).  ``sort=False`` preserves the caller's order — used
    after the user manually reorders clips in the workspace, so their
    chosen output order survives save/reload and rendering.  Overlap
    repair always happens in start order internally (earlier clip
    wins) regardless of output order."""
    cleaned = []
    for c in clips:
        start = min(max(0.0, float(c.start)), duration)
        end = min(max(0.0, float(c.end)), duration)
        if end - start < 0.1:
            raise ValidationError(
                f"Clip {start:.2f}s–{end:.2f}s is too short or invalid. "
                "Each clip needs an end time after its start time.")
        c.start, c.end = start, end
        cleaned.append(c)
    by_start = sorted(cleaned, key=lambda c: c.start)
    # trim overlaps: earlier clip wins, later clip start is pushed forward
    for i in range(1, len(by_start)):
        if by_start[i].start < by_start[i - 1].end:
            by_start[i].start = by_start[i - 1].end
            if by_start[i].end - by_start[i].start < 0.1:
                by_start[i].end = by_start[i].start  # dropped below
    alive = [c for c in cleaned if c.end - c.start >= 0.1]
    return alive if not sort else sorted(alive, key=lambda c: c.start)


def select_clips(candidates, style: StyleConfig, duration: float, *,
                 user_marks=()) -> list:
    """Pick the best non-overlapping clips up to the style's target length.

    Greedy by score (deterministic: ties broken by earlier start), then
    returned in timeline order with padding applied and overlaps merged.
    """
    duration = float(duration)
    if duration <= 0:
        raise ValidationError("Cannot select clips: source duration is zero.")
    marks = [float(m) for m in (user_marks or [])]
    target = duration * style.target_fraction
    if style.target_max_seconds:
        target = min(target, style.target_max_seconds)

    scored = []
    for seg in candidates:
        marked = any(seg.start - 1.0 <= m <= seg.end + 1.0 for m in marks)
        s, reasons = score_segment(seg, style, user_marked=marked)
        scored.append((s, seg, reasons, marked))
    # deterministic order: score desc, then start asc
    scored.sort(key=lambda t: (-t[0], t[1].start))

    chosen_idx = set()
    chosen_ids = []
    total = 0.0
    # map candidate index for neighbour checks
    index_of = {id(seg): i for i, seg in enumerate(candidates)}
    for s, seg, reasons, marked in scored:
        if s < style.min_score and not marked:
            continue
        i = index_of[id(seg)]
        neighbour = (i - 1 in chosen_idx) or (i + 1 in chosen_idx)
        # re-score with repetition penalty if adjacent to a chosen segment
        if neighbour:
            s2, reasons2 = score_segment(seg, style, user_marked=marked,
                                         neighbour_selected=True)
            if s2 < style.min_score and not marked:
                continue
            s, reasons = s2, reasons2
        if total >= target and chosen_ids and not marked:
            # User-marked segments are explicit intent: they are always
            # selected, even past the style's target length.
            continue
        # long segments: keep at most max_clip from the most active end —
        # simplest honest behaviour: cap the kept window, note it in reasons.
        start, end = seg.start, seg.end
        if seg.duration > style.max_clip_seconds:
            # keep the first max_clip window (scorer already flagged length);
            # for highlight styles the padding step below still applies.
            end = start + style.max_clip_seconds
            reasons = list(reasons) + [f"trimmed to {style.max_clip_seconds:.0f}s style maximum"]
        chosen_idx.add(i)
        chosen_ids.append(Clip(start=start, end=end, score=round(s, 4),
                               reasons=reasons, enabled=True, manual=False))
        total += (end - start)
        if total >= target:
            # still allow user-marked segments later in the loop? No —
            # deterministic stop keeps behaviour predictable & testable.
            if not any(mk for _, _, _, mk in scored):
                pass

    # pad + clamp + merge overlaps, timeline order
    padded = []
    for c in sorted(chosen_ids, key=lambda c: c.start):
        c.start = max(0.0, c.start - style.pad_before)
        c.end = min(duration, c.end + style.pad_after)
        padded.append(c)
    result = []
    for c in padded:
        if result and c.start < result[-1].end:
            # overlapping padding: extend previous, absorb this clip's tail
            if c.end > result[-1].end:
                result[-1].end = c.end
                if "merged with adjacent selection (padding overlap)" not in result[-1].reasons:
                    result[-1].reasons.append("merged with adjacent selection (padding overlap)")
            continue
        result.append(c)
    if not result:
        # Guarantee a usable edit: fall back to the single best segment.
        if scored:
            s, seg, reasons, _ = scored[0]
            result = [Clip(start=max(0.0, seg.start - style.pad_before),
                           end=min(duration, seg.end + style.pad_after),
                           score=round(s, 4),
                           reasons=list(reasons) + ["fallback: best available segment"],
                           enabled=True)]
        else:
            result = [Clip(start=0.0, end=min(duration, 30.0), score=0.0,
                           reasons=["fallback: first 30 seconds (no scene cuts detected)"],
                           enabled=True)]
    return sanitize_clips(result, duration)


def get_style(style_id: str) -> StyleConfig:
    try:
        return STYLES[style_id]
    except KeyError:
        raise ValidationError(
            f"Unknown editing style '{style_id}'. Choose one of: "
            + ", ".join(STYLES.keys()) + ".")
