"""The storage node: records the other nodes' streams into HDF5.

Storage is the odd one out -- an "equipment" with no equipment. It is a *consumer*
of RHEED and the chamber, so it can be perfectly healthy and still unable to
record because a source is down. StorageState.deps_available exists to say so out
loud rather than failing opaquely mid-growth.
"""

from __future__ import annotations

from .payloads.common import Empty
from .payloads.storage import (
    ArchiveState,
    ListRecordings,
    RecordingFrameMeta,
    RecordingFrameQuery,
    RecordingDetection,
    RecordingDetectionQuery,
    RecordingDetections,
    RecordingDetectionsQuery,
    FrameInterval,
    RecordingEventIn,
    RecordingEvents,
    RecordingEventsQuery,
    RecordingInfo,
    RecordingIntegration,
    RecordingIntegrationQuery,
    RecordingJpegMeta,
    RecordingJpegQuery,
    RecordingList,
    RecordingLog,
    RecordingLogQuery,
    RecordingName,
    StorageRequest,
    StorageState,
    StorageStatus,
)
from .spec import Capability, Codec, EquipmentContract, Kind, Op

STORAGE = Capability(
    name="storage",
    kind=Kind.RPC,
    doc="Start and stop an HDF5 recording session (format v2: typed columns, compressed "
        "frames, metadata snapshots and events; see lumi.storage.v2).",
    state=StorageState,
    ops=(
        # Named `start_recording`, not `start`: an op called `start` generates a client
        # method that shadows CapabilityClient.start(), so connecting the client would
        # silently fire a request instead. The contract now rejects such names outright.
        Op("start_recording", StorageRequest, StorageStatus),
        Op("stop_recording", Empty, StorageStatus),
        Op("add_recording_event", RecordingEventIn, StorageStatus,
           doc="Add an event to the recording in progress (its /events): a task starting "
               "or ending, an operator's note. Refused when nothing is recording."),
        Op("pause_recording", Empty, StorageStatus,
           doc="Pause the recording in progress without closing it: no camera frames, "
               "detections or RHEED integrations are kept until resume_recording; events "
               "and the chamber log still are, so the timeline has no gap. A "
               "recording_paused event marks it. Refused when nothing is recording."),
        Op("resume_recording", Empty, StorageStatus,
           doc="Keep everything again after pause_recording (recording_resumed event)."),
        Op("set_frame_interval", FrameInterval, StorageStatus,
           doc="Time-lapse: keep one camera frame (and detection pattern) every interval_s "
               "seconds, e.g. 600 during a long wait; 0 = every frame again (up to 5 fps, "
               "storage's limit, not the camera's rate). Kept through pause/resume. "
               "Integrations, detections' boxes, the log and events keep their full rate. A "
               "frame_interval event marks each change."),
    ),
)

ARCHIVE = Capability(
    name="archive",
    kind=Kind.RPC,
    doc="Recordings, read back: what is on disk, a frame by index, the RHEED integration "
        "traces, the chamber log, and (v2) the metadata, events and detections each file "
        "carries. The recording in progress can be read too (v2). A recording is named "
        "by its file stem, which is `record_name` in growth.db.",
    state=ArchiveState,
    ops=(
        Op("list_recordings", ListRecordings, RecordingList,
           doc="Recordings on disk, newest name first, with frame/log counts and time span."),
        Op("recording_info", RecordingName, RecordingInfo,
           doc="One recording in full: frame shape, every frame's time (for a scrubber), "
               "the log columns and the integration boxes."),
        Op("recording_frame", RecordingFrameQuery, RecordingFrameMeta, response_codec=Codec.NPY,
           doc="One recorded frame, lossless -- for analysis. A browser wants "
               "recording_frame_jpeg."),
        Op("recording_frame_jpeg", RecordingJpegQuery, RecordingJpegMeta, response_codec=Codec.RAW,
           doc="One recorded frame as a greyscale JPEG, contrast fixed per recording "
               "unless low/high are given. The body is the JFIF buffer."),
        Op("recording_integration", RecordingIntegrationQuery, RecordingIntegration,
           doc="Each integration box's intensity (mean/max/min) over the recording -- the "
               "RHEED oscillation curves."),
        Op("recording_log", RecordingLogQuery, RecordingLog,
           doc="The chamber log rows recorded alongside the frames, as columns."),
        Op("recording_events", RecordingEventsQuery, RecordingEvents,
           doc="What happened during the recording: tasks, chamber events, camera and "
               "detection changes. Empty for v1 files."),
        Op("recording_detections", RecordingDetectionsQuery, RecordingDetections,
           doc="The detector's output over the recording: box counts and class scores "
               "per detection, thinned to max_points."),
        Op("recording_detection", RecordingDetectionQuery, RecordingDetection,
           doc="One detection's boxes, crop and class scores."),
    ),
)

STORAGE_NODE = EquipmentContract(
    name="storage",
    exchange="STORAGE",
    version="2.1",
    capabilities=(STORAGE, ARCHIVE),
)
