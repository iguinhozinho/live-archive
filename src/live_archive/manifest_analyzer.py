from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

from live_archive.logger import get_logger

log = get_logger("manifest_analyzer")


def _tag_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1].lower()


def _attr_int(element: ET.Element, name: str) -> int | None:
    raw = element.attrib.get(name)
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _inherit_attr(child: ET.Element, parent: ET.Element, name: str) -> str | None:
    return child.attrib.get(name) or parent.attrib.get(name)


def _direct_child(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in element if _tag_name(child) == name), None)


def _find_segment_template(
    representation: ET.Element,
    parents: dict[ET.Element, ET.Element],
) -> ET.Element | None:
    current: ET.Element | None = representation
    while current is not None:
        template = _direct_child(current, "segmenttemplate")
        if template is not None:
            return template
        current = parents.get(current)
    return None


def _segment_template_summary(template: ET.Element | None) -> dict | None:
    if template is None:
        return None

    raw_timescale = _attr_int(template, "timescale")
    timescale = raw_timescale if raw_timescale and raw_timescale > 0 else 1
    duration = _attr_int(template, "duration")
    timeline = _direct_child(template, "segmenttimeline")
    entries: list[tuple[int | None, int, int]] = []
    if timeline is not None:
        cursor: int | None = 0
        for entry in timeline:
            if _tag_name(entry) != "s":
                continue
            segment_duration = _attr_int(entry, "d")
            if not segment_duration or segment_duration <= 0:
                continue
            start = _attr_int(entry, "t")
            if start is None:
                start = cursor
            repeat = _attr_int(entry, "r") or 0
            entries.append((start, segment_duration, repeat))
            cursor = (
                start + segment_duration * (repeat + 1)
                if start is not None and repeat >= 0
                else None
            )

    has_negative_repeat = any(repeat < 0 for _, _, repeat in entries)
    known_segment_count = (
        sum(repeat + 1 for _, _, repeat in entries)
        if entries and not has_negative_repeat
        else None
    )
    starts_are_known = bool(entries) and all(start is not None for start, _, _ in entries)
    first_time = entries[0][0] / timescale if starts_are_known else None
    last_time = None
    if starts_are_known and not has_negative_repeat:
        start, segment_duration, repeat = entries[-1]
        assert start is not None
        last_time = (start + segment_duration * (repeat + 1)) / timescale

    return {
        "timescale": timescale,
        "start_number": _attr_int(template, "startNumber"),
        "segment_duration_seconds": duration / timescale if duration and duration > 0 else None,
        "timeline_entry_count": len(entries) if timeline is not None else None,
        "timeline_segment_count": known_segment_count,
        "timeline_start_seconds": first_time,
        "timeline_end_seconds": last_time,
        "timeline_has_negative_repeat": has_negative_repeat,
    }


def analyze_mpd_text(mpd_text: str) -> dict:
    root = ET.fromstring(mpd_text)
    representations: list[dict] = []
    parents = {child: parent for parent in root.iter() for child in parent}

    for adaptation in root.iter():
        if _tag_name(adaptation) != "adaptationset":
            continue

        content_type = (
            adaptation.attrib.get("contentType")
            or adaptation.attrib.get("mimeType", "").split("/", 1)[0]
            or "unknown"
        ).lower()

        for representation in adaptation:
            if _tag_name(representation) != "representation":
                continue

            mime_type = _inherit_attr(representation, adaptation, "mimeType") or ""
            rep_type = content_type
            if rep_type == "unknown" and "/" in mime_type:
                rep_type = mime_type.split("/", 1)[0].lower()

            bandwidth = _attr_int(representation, "bandwidth")
            width = _attr_int(representation, "width")
            height = _attr_int(representation, "height")

            representations.append(
                {
                    "id": representation.attrib.get("id"),
                    "type": rep_type,
                    "mime_type": mime_type or None,
                    "codecs": _inherit_attr(representation, adaptation, "codecs"),
                    "bandwidth_bps": bandwidth,
                    "bandwidth_kbps": round(bandwidth / 1000) if bandwidth else None,
                    "width": width,
                    "height": height,
                    "fps": representation.attrib.get("frameRate") or adaptation.attrib.get("frameRate"),
                    "segment_template": _segment_template_summary(
                        _find_segment_template(representation, parents)
                    ),
                }
            )

    video_reps = [rep for rep in representations if rep.get("type") == "video"]
    audio_reps = [rep for rep in representations if rep.get("type") == "audio"]

    best_video = max(
        video_reps,
        key=lambda rep: (
            rep.get("bandwidth_bps") or 0,
            rep.get("height") or 0,
            rep.get("width") or 0,
        ),
        default=None,
    )
    best_audio = max(audio_reps, key=lambda rep: rep.get("bandwidth_bps") or 0, default=None)

    return {
        "mpd_type": root.attrib.get("type"),
        "minimum_update_period": root.attrib.get("minimumUpdatePeriod"),
        "time_shift_buffer_depth": root.attrib.get("timeShiftBufferDepth"),
        "availability_start_time": root.attrib.get("availabilityStartTime"),
        "publish_time": root.attrib.get("publishTime"),
        "suggested_presentation_delay": root.attrib.get("suggestedPresentationDelay"),
        "media_presentation_duration": root.attrib.get("mediaPresentationDuration"),
        "representation_count": len(representations),
        "video_representation_count": len(video_reps),
        "audio_representation_count": len(audio_reps),
        "best_video": best_video,
        "best_audio": best_audio,
        "representations": representations,
    }


def analyze_mpd_file(filepath: Path | str) -> dict:
    path = Path(filepath)
    return analyze_mpd_text(path.read_text(encoding="utf-8", errors="replace"))


def write_mpd_analysis(mpd_path: Path | str, output_path: Path | str | None = None) -> Path | None:
    source = Path(mpd_path)
    destination = Path(output_path) if output_path else Path(str(source) + ".analysis.json")
    try:
        analysis = analyze_mpd_file(source)
        destination.write_text(json.dumps(analysis, indent=2, ensure_ascii=False), encoding="utf-8")
        best_video = analysis.get("best_video") or {}
        if best_video:
            log.info(
                "Analise MPD salva: %s | representacao de maior banda=%sx%s %skbps",
                destination,
                best_video.get("width") or "?",
                best_video.get("height") or "?",
                best_video.get("bandwidth_kbps") or "?",
            )
        else:
            log.info("Analise MPD salva: %s | nenhuma representacao de video encontrada", destination)
        return destination
    except Exception as exc:
        log.warning("Nao foi possivel analisar MPD %s: %s", source, exc)
        return None
