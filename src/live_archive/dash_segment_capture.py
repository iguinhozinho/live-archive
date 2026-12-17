from __future__ import annotations

import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import Iterable
from urllib.parse import urljoin

import requests

from live_archive.logger import get_logger
from live_archive.redaction import sanitize_sensitive_text


log = get_logger("dash_segment_capture")


class UnsupportedDashManifest(ValueError):
    """Raised when a DASH manifest cannot be recorded without guessing."""


@dataclass(frozen=True)
class SegmentRef:
    timestamp: int
    number: int
    duration: int


@dataclass(frozen=True)
class DashRepresentation:
    kind: str
    representation_id: str
    bandwidth: int
    width: int | None
    height: int | None
    codecs: str | None
    timescale: int
    segments: tuple[SegmentRef, ...]
    base_url: str = field(repr=False)
    media_template: str = field(repr=False)
    initialization_template: str = field(repr=False)

    def url_for(self, template: str, segment: SegmentRef) -> str:
        values = {
            "RepresentationID": self.representation_id,
            "Bandwidth": str(self.bandwidth),
            "Number": str(segment.number),
            "Time": str(segment.timestamp),
        }

        def replace_token(match: re.Match[str]) -> str:
            if match.group(0) == "$$":
                return "\x00"
            name, format_spec = match.group(1), match.group(2)
            value = values[name]
            if format_spec:
                value = f"{int(value):0{int(format_spec[2:-1])}d}"
            return value

        expanded = _TEMPLATE_TOKEN.sub(replace_token, template)
        if re.search(r"\$[^$]+\$", expanded):
            raise UnsupportedDashManifest("template DASH contem variavel nao suportada")
        expanded = expanded.replace("\x00", "$")
        return urljoin(self.base_url, expanded)

    @property
    def initialization_url(self) -> str:
        first = self.segments[0]
        return self.url_for(self.initialization_template, first)

    def segment_url(self, segment: SegmentRef) -> str:
        return self.url_for(self.media_template, segment)

    def position(self, segment: SegmentRef) -> Fraction:
        return Fraction(segment.timestamp, self.timescale)

    def end_position(self, segment: SegmentRef) -> Fraction:
        return Fraction(segment.timestamp + segment.duration, self.timescale)


@dataclass(frozen=True)
class DashSegmentPair:
    position: Fraction
    video: SegmentRef
    audio: SegmentRef


@dataclass(frozen=True)
class LiveDashManifest:
    video: DashRepresentation
    audio: DashRepresentation
    pairs: tuple[DashSegmentPair, ...]
    time_shift_buffer_depth: str | None
    minimum_update_period: str | None


@dataclass(frozen=True)
class CaptureOutcome:
    supported: bool
    started: bool
    path: Path | None
    report_path: Path | None
    work_dir: Path | None
    reason: str


_TEMPLATE_TOKEN = re.compile(r"\$\$|\$(RepresentationID|Bandwidth|Number|Time)(%0\d+d)?\$")
_MAX_TRACK_ALIGNMENT_SECONDS = Fraction(1, 4)
def _tag_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1].lower()


def _direct_child(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in element if _tag_name(child) == name), None)


def _integer(value: str | None, *, default: int | None = None) -> int | None:
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _ancestry(element: ET.Element, parents: dict[ET.Element, ET.Element]) -> list[ET.Element]:
    chain = [element]
    while chain[-1] in parents:
        chain.append(parents[chain[-1]])
    return list(reversed(chain))


def _expand_timeline(timeline: ET.Element, start_number: int, max_segments: int) -> tuple[SegmentRef, ...]:
    entries = [entry for entry in timeline if _tag_name(entry) == "s"]
    result: list[SegmentRef] = []
    cursor: int | None = 0
    number = start_number

    for index, entry in enumerate(entries):
        duration = _integer(entry.attrib.get("d"))
        if duration is None or duration <= 0:
            raise UnsupportedDashManifest("SegmentTimeline contem duracao invalida")
        timestamp = _integer(entry.attrib.get("t"), default=cursor)
        if timestamp is None:
            raise UnsupportedDashManifest("nao foi possivel inferir o timestamp do segmento")
        repeat = _integer(entry.attrib.get("r"), default=0)
        if repeat is None or repeat < -1:
            raise UnsupportedDashManifest("SegmentTimeline contem repeticao invalida")

        if repeat == -1:
            next_timestamp = _integer(entries[index + 1].attrib.get("t")) if index + 1 < len(entries) else None
            distance = next_timestamp - timestamp if next_timestamp is not None else 0
            if distance <= 0 or distance % duration:
                raise UnsupportedDashManifest("repeticao aberta no SegmentTimeline nao tem limite determinavel")
            repeat = distance // duration - 1

        count = repeat + 1
        if len(result) + count > max_segments:
            raise UnsupportedDashManifest("SegmentTimeline excede o limite de segmentos suportado")
        for repetition in range(count):
            result.append(SegmentRef(timestamp + repetition * duration, number, duration))
            number += 1
        cursor = timestamp + count * duration

    if not result:
        raise UnsupportedDashManifest("SegmentTimeline nao contem segmentos")
    return tuple(result)


def _representation_context(
    representation: ET.Element,
    parents: dict[ET.Element, ET.Element],
    manifest_url: str,
) -> tuple[dict[str, str], ET.Element | None, str]:
    attributes: dict[str, str] = {}
    timeline: ET.Element | None = None
    base_url = manifest_url

    for node in _ancestry(representation, parents):
        base = _direct_child(node, "baseurl")
        if base is not None and base.text and base.text.strip():
            base_url = urljoin(base_url, base.text.strip())

        template = _direct_child(node, "segmenttemplate")
        if template is None:
            continue
        attributes.update(template.attrib)
        inherited_timeline = _direct_child(template, "segmenttimeline")
        if inherited_timeline is not None:
            timeline = inherited_timeline

    return attributes, timeline, base_url


def _parse_representation(
    kind: str,
    adaptation: ET.Element,
    representation: ET.Element,
    parents: dict[ET.Element, ET.Element],
    manifest_url: str,
    max_segments: int,
) -> DashRepresentation:
    attributes, timeline, base_url = _representation_context(representation, parents, manifest_url)
    media_template = attributes.get("media")
    initialization_template = attributes.get("initialization")
    if not media_template or not initialization_template or timeline is None:
        raise UnsupportedDashManifest("DASH requer SegmentTemplate com initialization, media e SegmentTimeline")

    representation_id = representation.attrib.get("id")
    bandwidth = _integer(representation.attrib.get("bandwidth"))
    if not representation_id or bandwidth is None or bandwidth <= 0:
        raise UnsupportedDashManifest("Representation sem ID ou bandwidth utilizavel")

    timescale = _integer(attributes.get("timescale"), default=1)
    start_number = _integer(attributes.get("startNumber"), default=1)
    if timescale is None or timescale <= 0 or start_number is None or start_number < 0:
        raise UnsupportedDashManifest("SegmentTemplate contem timescale ou startNumber invalido")
    segments = _expand_timeline(timeline, start_number, max_segments)

    result = DashRepresentation(
        kind=kind,
        representation_id=representation_id,
        bandwidth=bandwidth,
        width=_integer(representation.attrib.get("width")),
        height=_integer(representation.attrib.get("height")),
        codecs=representation.attrib.get("codecs") or adaptation.attrib.get("codecs"),
        timescale=timescale,
        segments=segments,
        base_url=base_url,
        media_template=media_template,
        initialization_template=initialization_template,
    )
    result.initialization_url
    result.segment_url(segments[0])
    return result


def parse_live_mpd(
    mpd_text: str,
    manifest_url: str,
    *,
    max_segments: int = 20_000,
) -> LiveDashManifest:
    try:
        root = ET.fromstring(mpd_text)
    except ET.ParseError as exc:
        raise UnsupportedDashManifest("MPD XML invalido") from exc

    if root.attrib.get("type", "static").lower() != "dynamic":
        raise UnsupportedDashManifest("manifesto DASH nao e dinamico")

    parents = {child: parent for parent in root.iter() for child in parent}
    representations: dict[str, list[tuple[ET.Element, ET.Element]]] = {"video": [], "audio": []}
    for adaptation in root.iter():
        if _tag_name(adaptation) != "adaptationset":
            continue
        adaptation_mime = adaptation.attrib.get("mimeType", "")
        adaptation_kind = adaptation.attrib.get("contentType") or adaptation_mime.split("/", 1)[0]
        for representation in adaptation:
            if _tag_name(representation) != "representation":
                continue
            mime_type = representation.attrib.get("mimeType") or adaptation_mime
            kind = (adaptation_kind or mime_type.split("/", 1)[0]).lower()
            if kind in representations:
                representations[kind].append((adaptation, representation))

    selected: dict[str, DashRepresentation] = {}
    for kind, candidates in representations.items():
        if not candidates:
            raise UnsupportedDashManifest(f"MPD sem Representation de {kind}")

        def selection_key(item: tuple[ET.Element, ET.Element]) -> tuple[int, int, int, int]:
            representation = item[1]
            width = _integer(representation.attrib.get("width"), default=0) or 0
            height = _integer(representation.attrib.get("height"), default=0) or 0
            bandwidth = _integer(representation.attrib.get("bandwidth"), default=0) or 0
            return bandwidth, width * height, height, width

        adaptation, representation = max(candidates, key=selection_key)
        selected[kind] = _parse_representation(
            kind, adaptation, representation, parents, manifest_url, max_segments
        )

    video, audio = selected["video"], selected["audio"]
    pairs = _pair_track_segments(video, audio)
    if not pairs:
        raise UnsupportedDashManifest("faixas de audio e video nao compartilham timestamps de segmentos")
    return LiveDashManifest(
        video=video,
        audio=audio,
        pairs=pairs,
        time_shift_buffer_depth=root.attrib.get("timeShiftBufferDepth"),
        minimum_update_period=root.attrib.get("minimumUpdatePeriod"),
    )


def _pair_track_segments(
    video: DashRepresentation,
    audio: DashRepresentation,
    *,
    max_start_offset: Fraction = _MAX_TRACK_ALIGNMENT_SECONDS,
) -> tuple[DashSegmentPair, ...]:
    """Pair one-to-one by nearest segment start, tolerating small track clock offsets."""
    video_segments = sorted(video.segments, key=video.position)
    audio_segments = sorted(audio.segments, key=audio.position)
    video_index = audio_index = 0
    pairs: list[DashSegmentPair] = []

    while video_index < len(video_segments) and audio_index < len(audio_segments):
        video_segment = video_segments[video_index]
        audio_segment = audio_segments[audio_index]
        video_position = video.position(video_segment)
        audio_position = audio.position(audio_segment)
        shortest_duration = min(
            Fraction(video_segment.duration, video.timescale),
            Fraction(audio_segment.duration, audio.timescale),
        )
        tolerance = min(max_start_offset, shortest_duration / 4)
        offset = video_position - audio_position

        if abs(offset) <= tolerance:
            pairs.append(DashSegmentPair(video_position, video_segment, audio_segment))
            video_index += 1
            audio_index += 1
        elif offset < 0:
            video_index += 1
        else:
            audio_index += 1

    return tuple(pairs)


def limit_preroll(
    pairs: Iterable[DashSegmentPair],
    max_seconds: float,
    *,
    video_timescale: int,
) -> tuple[DashSegmentPair, ...]:
    ordered = tuple(sorted(pairs, key=lambda pair: pair.position))
    if not ordered or max_seconds <= 0:
        return ordered
    latest_end = max(
        pair.position + Fraction(pair.video.duration, video_timescale)
        for pair in ordered
    )
    cutoff = latest_end - Fraction(str(max_seconds))
    return tuple(
        pair
        for pair in ordered
        if pair.position + Fraction(pair.video.duration, video_timescale) > cutoff
    )


_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.instagram.com/",
    "Accept": "*/*",
}


def _fetch_bytes(url: str, *, attempts: int = 3) -> tuple[bytes | None, str | None]:
    for attempt in range(max(1, attempts)):
        try:
            with requests.get(url, headers=_HTTP_HEADERS, timeout=(8, 25), allow_redirects=False) as response:
                status = response.status_code
                if status == 200:
                    if response.content:
                        return response.content, None
                    return None, "empty_response"
            reason = f"http_{status}"
            if 400 <= status < 500 and status not in {404, 429}:
                return None, reason
        except requests.RequestException as exc:
            reason = type(exc).__name__

        if attempt + 1 < attempts:
            time.sleep(0.35 * (attempt + 1))
    return None, reason


def _fetch_manifest(url: str) -> tuple[str | None, bool, str | None]:
    try:
        with requests.get(url, headers=_HTTP_HEADERS, timeout=(8, 25), allow_redirects=False) as response:
            ended = "x-fb-video-broadcast-ended" in {
                key.lower() for key in response.headers
            }
            if response.status_code != 200:
                return None, ended, f"http_{response.status_code}"
            return response.text, ended, None
    except requests.RequestException as exc:
        return None, False, type(exc).__name__


def _representation_summary(representation: DashRepresentation) -> dict:
    return {
        "id": representation.representation_id,
        "bandwidth_bps": representation.bandwidth,
        "width": representation.width,
        "height": representation.height,
        "codecs": representation.codecs,
        "timescale": representation.timescale,
    }


def _write_capture_report(path: Path, report: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        log.warning("Nao foi possivel salvar o relatorio DASH (%s)", type(exc).__name__)
        temporary.unlink(missing_ok=True)


def _remove_track_files(work_dir: Path, output_path: Path) -> None:
    try:
        if work_dir.parent.resolve() != output_path.parent.resolve():
            return
        if work_dir.name != f"{output_path.name}.segments":
            return
        for name in ("video.track.mp4", "audio.track.mp4"):
            (work_dir / name).unlink(missing_ok=True)
        work_dir.rmdir()
    except OSError as exc:
        log.warning("Artefatos DASH vazios foram mantidos (%s).", type(exc).__name__)


def _same_representation(previous: DashRepresentation, current: DashRepresentation) -> bool:
    return (
        previous.representation_id == current.representation_id
        and previous.bandwidth == current.bandwidth
        and previous.width == current.width
        and previous.height == current.height
        and previous.codecs == current.codecs
        and previous.timescale == current.timescale
    )


def _manifest_retry_delay(failures: int, poll_interval_seconds: float) -> float:
    exponential = 2 ** min(max(0, failures - 1), 5)
    return min(30.0, max(0.25, poll_interval_seconds, float(exponential)))


def _download_pair_batch(
    pairs: tuple[tuple[LiveDashManifest, DashSegmentPair], ...],
    video_path: Path,
    audio_path: Path,
) -> tuple[int, list[Fraction]]:
    if not pairs:
        return 0, []

    jobs: dict[Fraction, tuple[object, object]] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(pairs) * 2)) as executor:
        for manifest, pair in pairs:
            jobs[pair.position] = (
                executor.submit(_fetch_bytes, manifest.video.segment_url(pair.video)),
                executor.submit(_fetch_bytes, manifest.audio.segment_url(pair.audio)),
            )

        written = 0
        missing: list[Fraction] = []
        for manifest, pair in pairs:
            video_future, audio_future = jobs[pair.position]
            video_data, video_error = video_future.result()
            audio_data, audio_error = audio_future.result()
            # Retry before appending later pairs; never append stale media at the end.
            if not video_data and video_error == "http_404":
                video_data, video_error = _fetch_bytes(manifest.video.segment_url(pair.video), attempts=1)
            if not audio_data and audio_error == "http_404":
                audio_data, audio_error = _fetch_bytes(manifest.audio.segment_url(pair.audio), attempts=1)
            if not video_data or not audio_data:
                reason = "/".join(value for value in (video_error, audio_error) if value) or "missing_track"
                log.warning(
                    "Par de segmentos DASH incompleto em t=%s; mantendo alinhamento A/V (%s).",
                    pair.video.timestamp,
                    reason,
                )
                missing.append(pair.position)
                continue

            with video_path.open("ab") as video_file:
                video_file.write(video_data)
            with audio_path.open("ab") as audio_file:
                audio_file.write(audio_data)
            written += 1
    return written, missing


def _mux_tracks(video_path: Path, audio_path: Path, output_path: Path) -> tuple[bool, str]:
    command = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-fflags", "+genpts+discardcorrupt",
        "-i", str(video_path), "-i", str(audio_path),
        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
        "-max_interleave_delta", "0", "-avoid_negative_ts", "make_zero",
        "-f", "matroska", str(output_path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, type(exc).__name__
    if result.returncode != 0:
        return False, sanitize_sensitive_text((result.stderr or "")[-1200:]) or f"ffmpeg_{result.returncode}"
    if not output_path.is_file() or output_path.stat().st_size <= 0:
        return False, "ffmpeg_empty_output"
    return True, "ok"


def record_live_mpd(
    manifest_url: str,
    output_path: Path | str,
    *,
    max_preroll_seconds: float = 30,
    poll_interval_seconds: float = 2,
    end_idle_seconds: float = 180,
    max_segments_per_manifest: int = 20_000,
) -> CaptureOutcome:
    """Record aligned fMP4 DASH audio/video segments, including a bounded live-window pre-roll."""
    output_path = Path(output_path)
    report_path = output_path.with_suffix(output_path.suffix + ".segments.json")
    work_dir = output_path.with_suffix(output_path.suffix + ".segments")
    if not manifest_url.startswith(("http://", "https://")):
        return CaptureOutcome(False, False, None, None, None, "invalid_manifest_url")

    initial_text, ended, fetch_error = _fetch_manifest(manifest_url)
    if not initial_text:
        return CaptureOutcome(False, False, None, None, None, fetch_error or "manifest_unavailable")
    try:
        initial = parse_live_mpd(initial_text, manifest_url, max_segments=max_segments_per_manifest)
        initial_pairs = limit_preroll(
            initial.pairs,
            max_preroll_seconds,
            video_timescale=initial.video.timescale,
        )
        video_init_url = initial.video.initialization_url
        audio_init_url = initial.audio.initialization_url
    except (UnsupportedDashManifest, IndexError) as exc:
        return CaptureOutcome(False, False, None, None, None, str(exc))

    if work_dir.exists():
        return CaptureOutcome(False, False, None, None, None, "segment_work_directory_exists")
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return CaptureOutcome(False, False, None, None, None, type(exc).__name__)

    video_path = work_dir / "video.track.mp4"
    audio_path = work_dir / "audio.track.mp4"
    video_init, video_error = _fetch_bytes(video_init_url)
    audio_init, audio_error = _fetch_bytes(audio_init_url)
    if not video_init or not audio_init:
        log.warning(
            "Segmentos de inicializacao DASH indisponiveis; usando gravador FFmpeg existente (%s/%s).",
            video_error or "ok",
            audio_error or "ok",
        )
        return CaptureOutcome(False, False, None, None, None, "initialization_segment_unavailable")

    try:
        work_dir.mkdir()
    except OSError as exc:
        return CaptureOutcome(False, False, None, None, None, type(exc).__name__)
    try:
        video_path.write_bytes(video_init)
        audio_path.write_bytes(audio_init)
    except OSError as exc:
        _remove_track_files(work_dir, output_path)
        return CaptureOutcome(False, False, None, None, None, type(exc).__name__)
    report = {
        "version": 1,
        "backend": "dash_segment_capture",
        "started_at_unix": time.time(),
        "representations": {
            "video": _representation_summary(initial.video),
            "audio": _representation_summary(initial.audio),
        },
        "time_shift_buffer_depth": initial.time_shift_buffer_depth,
        "minimum_update_period": initial.minimum_update_period,
        "max_preroll_seconds": max_preroll_seconds,
        "initial_pairs_available": len(initial.pairs),
        "initial_pairs_selected": len(initial_pairs),
        "pairs_attempted": 0,
        "pairs_written": 0,
        "missing_positions": [],
        "stop_reason": None,
    }
    _write_capture_report(report_path, report)
    log.info(
        "Captura DASH segmentada iniciada: video=%s %sx%s (%s bps), audio=%s (%s pares de pre-roll).",
        initial.video.representation_id,
        initial.video.width or "?",
        initial.video.height or "?",
        initial.video.bandwidth,
        initial.audio.representation_id,
        len(initial_pairs),
    )

    seen_positions = {pair.position for pair in initial.pairs}
    pending: list[tuple[LiveDashManifest, DashSegmentPair]] = [(initial, pair) for pair in initial_pairs]
    last_new_segment_at = time.monotonic()
    next_poll_at = last_new_segment_at
    consecutive_manifest_failures = 0
    terminal_reason = "broadcast_ended_header" if ended else "idle_timeout"
    started = True

    try:
        while True:
            if pending:
                batch = tuple(pending[:4])
                del pending[:4]
                report["pairs_attempted"] += len(batch)
                written, missing = _download_pair_batch(batch, video_path, audio_path)
                report["pairs_written"] += written
                for position in missing:
                    value = str(position)
                    if value not in report["missing_positions"]:
                        report["missing_positions"].append(value)
                _write_capture_report(report_path, report)
            else:
                now = time.monotonic()
                if ended:
                    break
                if now >= next_poll_at:
                    text, ended_header, error = _fetch_manifest(manifest_url)
                    if error or not text:
                        consecutive_manifest_failures += 1
                        delay = _manifest_retry_delay(consecutive_manifest_failures, poll_interval_seconds)
                        next_poll_at = time.monotonic() + delay
                        log.warning("Atualizacao do MPD falhou durante captura (%s).", error or "empty_response")
                    else:
                        consecutive_manifest_failures = 0
                        next_poll_at = time.monotonic() + max(0.25, poll_interval_seconds)
                        try:
                            current = parse_live_mpd(
                                text,
                                manifest_url,
                                max_segments=max_segments_per_manifest,
                            )
                        except UnsupportedDashManifest as exc:
                            terminal_reason = f"manifest_changed_unsupported: {exc}"
                            log.warning("MPD mudou para formato nao suportado; finalizando segmentos ja obtidos.")
                            break

                        if not _same_representation(initial.video, current.video) or not _same_representation(
                            initial.audio, current.audio
                        ):
                            terminal_reason = "representation_changed"
                            log.warning("Representacao DASH mudou durante a captura; finalizando sem misturar codecs.")
                            break

                        new_pairs = [
                            pair for pair in current.pairs
                            if pair.position not in seen_positions
                        ]
                        if new_pairs:
                            new_pairs.sort(key=lambda pair: pair.position)
                            seen_positions.update(pair.position for pair in new_pairs)
                            pending.extend((current, pair) for pair in new_pairs)
                            last_new_segment_at = time.monotonic()
                        if ended_header:
                            ended = True
                            terminal_reason = "broadcast_ended_header"
                    now = time.monotonic()
                    if now - last_new_segment_at >= max(30, end_idle_seconds):
                        terminal_reason = "no_new_segments_timeout"
                        log.warning(
                            "Nenhum novo segmento DASH ha %.0fs; encerrando com os segmentos preservados.",
                            now - last_new_segment_at,
                        )
                        break
                else:
                    time.sleep(min(0.25, max(0, next_poll_at - now)))
                continue

            if ended and not pending:
                break

        report["stop_reason"] = terminal_reason
        report["ended_at_unix"] = time.time()
        _write_capture_report(report_path, report)
        if report["pairs_written"] <= 0:
            _remove_track_files(work_dir, output_path)
            return CaptureOutcome(False, started, None, report_path, work_dir, "no_complete_segment_pairs")

        muxed, mux_reason = _mux_tracks(video_path, audio_path, output_path)
        if not muxed:
            log.error("Nao foi possivel muxar os segmentos DASH (%s); artefatos mantidos em %s.", mux_reason, work_dir)
            return CaptureOutcome(True, started, None, report_path, work_dir, f"mux_failed: {mux_reason}")
        log.info(
            "Captura DASH segmentada concluida: %s; pares_salvos=%s; posicoes_sem_recuperacao=%s; tentativas_de_download=%s; motivo=%s.",
            output_path.name,
            report["pairs_written"],
            len(report["missing_positions"]),
            report["pairs_attempted"],
            terminal_reason,
        )
        _remove_track_files(work_dir, output_path)
        return CaptureOutcome(True, started, output_path, report_path, work_dir, terminal_reason)
    except (OSError, requests.RequestException, subprocess.SubprocessError) as exc:
        report["stop_reason"] = f"capture_error: {type(exc).__name__}"
        report["ended_at_unix"] = time.time()
        _write_capture_report(report_path, report)
        log.error(
            "Erro na captura DASH segmentada (%s); segmentos recebidos permanecem em %s.",
            type(exc).__name__,
            work_dir,
        )
        return CaptureOutcome(True, started, None, report_path, work_dir, report["stop_reason"])
