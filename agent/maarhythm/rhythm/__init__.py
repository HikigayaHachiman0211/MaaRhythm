"""Chart IR, adapters, touch scheduler, visual sync, calibration, and player."""

from maarhythm.rhythm.adapters import (
    BestdoriAdapter,
    ChartAdapter,
    HolodoriAdapter,
    OurNotesAdapter,
    get_chart_adapter,
)
from maarhythm.rhythm.calibration import (
    FastSlowStats,
    compute_adaptive_offset_update,
    compute_offset_adjustment,
    parse_fast_slow_from_ocr,
)
from maarhythm.rhythm.chart_cache import (
    ChartNotFoundError,
    ChartParseError,
    ChartRepository,
)
from maarhythm.rhythm.ir import (
    FlickDirection,
    NormalizedChart,
    NormalizedNote,
    NoteType,
    SlidePoint,
)
from maarhythm.rhythm.live_feedback import (
    AdaptiveTimingController,
    TimingAdjustment,
    TimingFeedbackConfig,
    detect_fast_slow_badge,
)
from maarhythm.rhythm.player import PlaybackResult, RhythmAutoPlayer
from maarhythm.rhythm.sync_tracker import FirstNoteSyncTracker, NoteObservation
from maarhythm.rhythm.touch_scheduler import (
    FingerSlotAllocator,
    MaaControllerTouchBackend,
    RecordingTouchBackend,
    TooManySimultaneousContactsError,
    TouchBackend,
    TouchEvent,
    compile_touch_events,
)

__all__ = [
    "AdaptiveTimingController",
    "BestdoriAdapter",
    "ChartAdapter",
    "ChartNotFoundError",
    "ChartParseError",
    "ChartRepository",
    "FastSlowStats",
    "FingerSlotAllocator",
    "FirstNoteSyncTracker",
    "FlickDirection",
    "HolodoriAdapter",
    "MaaControllerTouchBackend",
    "NormalizedChart",
    "NormalizedNote",
    "NoteObservation",
    "NoteType",
    "OurNotesAdapter",
    "PlaybackResult",
    "RecordingTouchBackend",
    "RhythmAutoPlayer",
    "SlidePoint",
    "TimingAdjustment",
    "TimingFeedbackConfig",
    "TooManySimultaneousContactsError",
    "TouchBackend",
    "TouchEvent",
    "compile_touch_events",
    "compute_adaptive_offset_update",
    "compute_offset_adjustment",
    "detect_fast_slow_badge",
    "get_chart_adapter",
    "parse_fast_slow_from_ocr",
]
