from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from live_archive.config import (
    QUALITY_WARN_MANIFEST_BITRATE_RATIO,
    QUALITY_WARN_MAX_VIDEO_GAP_COUNT,
    QUALITY_WARN_MAX_VIDEO_GAP_SECONDS,
    QUALITY_WARN_MAX_AUDIO_GAP_SECONDS,
    QUALITY_WARN_MIN_BITRATE_KBPS,
)
from live_archive.logger import get_logger
from live_archive.media_finalizer import analyze_media_quality

log = get_logger("recording_quality")


@dataclass
class RecordingQualityReport:
    path: Path
    suspicious: bool
    issues: list[str] = field(default_factory=list)
    duration_seconds: float | None = None
    bitrate_kbps: float | None = None
    video_bitrate_kbps: float | None = None
    audio_bitrate_kbps: float | None = None
    video_gap_count: int = 0
    video_max_gap_seconds: float = 0
    audio_gap_count: int = 0
    audio_max_gap_seconds: float = 0
    has_audio: bool = False
    manifest_best_video_kbps: float | None = None
    video_width: int | None = None
    video_height: int | None = None
    manifest_best_video_width: int | None = None
    manifest_best_video_height: int | None = None

    def telegram_text(self, username: str) -> str:
        status = "suspeita" if self.suspicious else "ok"
        lines = [
            "RELATORIO DE QUALIDADE",
            "",
            f"Conta alvo: @{username}",
            f"Arquivo: {self.path.name}",
            f"Status: {status}",
            f"Duracao: {self.duration_seconds:.1f}s" if self.duration_seconds else "Duracao: N/A",
            f"Bitrate total: {self.bitrate_kbps:.0f} kbps" if self.bitrate_kbps else "Bitrate total: N/A",
            f"Gaps video: {self.video_gap_count} (maior {self.video_max_gap_seconds:.1f}s)",
        ]
        if self.video_bitrate_kbps:
            lines.append(f"Bitrate de video: {self.video_bitrate_kbps:.0f} kbps")
        if self.audio_bitrate_kbps:
            lines.append(f"Bitrate de audio: {self.audio_bitrate_kbps:.0f} kbps")
        if self.has_audio:
            lines.append(f"Gaps audio: {self.audio_gap_count} (maior {self.audio_max_gap_seconds:.1f}s)")
        if self.video_width and self.video_height:
            lines.append(f"Resolucao final: {self.video_width}x{self.video_height}")
        if self.manifest_best_video_kbps:
            lines.append(f"Banda da representacao selecionada no MPD: {self.manifest_best_video_kbps:.0f} kbps")
        if self.manifest_best_video_width and self.manifest_best_video_height:
            lines.append(
                "Representacao de maior banda no MPD: "
                f"{self.manifest_best_video_width}x{self.manifest_best_video_height}"
            )
        if self.issues:
            lines.extend(["", "Pontos de atencao:"])
            lines.extend(f"- {issue}" for issue in self.issues)
        return "\n".join(lines)


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace") or "{}")
        return payload if isinstance(payload, dict) else {}
    except Exception as exc:
        log.warning("Nao foi possivel ler JSON de qualidade %s: %s", path, exc)
        return {}


def _matching_mpd_analysis_path(media_path: Path) -> Path:
    return media_path.with_suffix(".mpd.analysis.json")


def _video_gap_from_health(media_path: Path) -> tuple[int, float]:
    health = _read_json(Path(str(media_path) + ".health.json"))
    summaries = health.get("timestamp_gaps") if isinstance(health, dict) else None
    if not isinstance(summaries, list):
        return 0, 0.0

    selected: dict | None = None
    for item in summaries:
        if not isinstance(item, dict):
            continue
        try:
            threshold = float(item.get("threshold_seconds") or 0)
        except (TypeError, ValueError):
            continue
        if item.get("stream") == "v:0" and threshold >= 1.0 and not item.get("error"):
            selected = item
            break
    if not selected:
        return 0, 0.0

    return int(selected.get("gap_count") or 0), float(selected.get("max_gap_seconds") or 0)


def _audio_gap_from_health(media_path: Path) -> tuple[int, float]:
    health = _read_json(Path(str(media_path) + ".health.json"))
    summaries = health.get("timestamp_gaps") if isinstance(health, dict) else None
    if not isinstance(summaries, list):
        return 0, 0.0

    selected: dict | None = None
    for item in summaries:
        if not isinstance(item, dict):
            continue
        try:
            threshold = float(item.get("threshold_seconds") or 0)
        except (TypeError, ValueError):
            continue
        if item.get("stream") == "a:0" and threshold >= 1.0 and not item.get("error"):
            selected = item
            break
    if not selected:
        return 0, 0.0

    return int(selected.get("gap_count") or 0), float(selected.get("max_gap_seconds") or 0)


def _manifest_best_video_kbps(media_path: Path) -> float | None:
    analysis = _read_json(_matching_mpd_analysis_path(media_path))
    best_video = analysis.get("best_video") if isinstance(analysis, dict) else None
    if not isinstance(best_video, dict):
        return None

    raw_kbps = best_video.get("bandwidth_kbps")
    if raw_kbps not in (None, ""):
        try:
            return float(raw_kbps)
        except (TypeError, ValueError):
            pass

    raw_bps = best_video.get("bandwidth_bps")
    if raw_bps not in (None, ""):
        try:
            return float(raw_bps) / 1000
        except (TypeError, ValueError):
            pass

    return None


def _positive_dimension(value: object) -> int | None:
    try:
        dimension = int(value)
    except (TypeError, ValueError):
        return None
    return dimension if dimension > 0 else None


def build_recording_quality_report(filepath: Path | str) -> RecordingQualityReport:
    path = Path(filepath)
    quality = analyze_media_quality(path)
    validation = quality.validation
    video_width = _positive_dimension(getattr(validation, "video_width", None))
    video_height = _positive_dimension(getattr(validation, "video_height", None))
    gap_count, max_gap = _video_gap_from_health(path)
    if not gap_count and not max_gap:
        gap_count = quality.video_gap_count
        max_gap = quality.video_max_gap_seconds
    audio_gap_count, audio_max_gap = _audio_gap_from_health(path)
    if not audio_gap_count and not audio_max_gap:
        audio_gap_count = getattr(quality, "audio_gap_count", 0)
        audio_max_gap = getattr(quality, "audio_max_gap_seconds", 0.0)

    manifest_best_kbps = _manifest_best_video_kbps(path)
    video_bitrate_kbps = getattr(quality, "video_bitrate_kbps", None)
    audio_bitrate_kbps = getattr(quality, "audio_bitrate_kbps", None)
    manifest_analysis = _read_json(_matching_mpd_analysis_path(path))
    manifest_best_video = manifest_analysis.get("best_video") or {}
    manifest_width = _positive_dimension(manifest_best_video.get("width"))
    manifest_height = _positive_dimension(manifest_best_video.get("height"))
    issues: list[str] = []
    # Remux can flatten broken DTS, so inspect capture evidence as well.
    for capture_log in (path.with_suffix(".ffmpeg.log"), path.with_suffix(".raw.ffmpeg.log"), path.with_suffix(".ytdlp.log")):
        if not capture_log.is_file():
            continue
        count = 0
        with capture_log.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if "non-monoton" in line.lower() or "non monoton" in line.lower():
                    count += 1
        if count:
            issues.append(f"captura apresentou {count} erros de timestamps DTS; audio/video requer revisao")
    progress = _read_json(path.with_suffix(".progress.json"))
    if progress.get("stalled"):
        issues.append("captura interrompida por ausencia de progresso; arquivo pode estar incompleto")
    if not validation.valid:
        issues.extend(validation.issues)

    if (
        video_width
        and video_height
        and manifest_width
        and manifest_height
        and video_width * video_height < manifest_width * manifest_height
    ):
        issues.append(
            "resolucao final abaixo da representacao de maior banda do MPD "
            f"({video_width}x{video_height} < {manifest_width}x{manifest_height})"
        )

    if quality.bitrate_kbps and quality.bitrate_kbps < QUALITY_WARN_MIN_BITRATE_KBPS:
        issues.append(
            f"bitrate total baixo ({quality.bitrate_kbps:.0f} kbps < {QUALITY_WARN_MIN_BITRATE_KBPS:.0f} kbps)"
        )

    if max_gap > QUALITY_WARN_MAX_VIDEO_GAP_SECONDS:
        issues.append(
            f"gap de video alto ({max_gap:.1f}s > {QUALITY_WARN_MAX_VIDEO_GAP_SECONDS:.1f}s)"
        )

    if gap_count > QUALITY_WARN_MAX_VIDEO_GAP_COUNT:
        issues.append(
            f"muitos gaps de video ({gap_count} > {QUALITY_WARN_MAX_VIDEO_GAP_COUNT})"
        )

    if audio_max_gap > QUALITY_WARN_MAX_AUDIO_GAP_SECONDS:
        issues.append(
            f"gap de audio alto ({audio_max_gap:.1f}s > {QUALITY_WARN_MAX_AUDIO_GAP_SECONDS:.1f}s)"
        )

    if manifest_best_kbps and video_bitrate_kbps:
        expected_floor = manifest_best_kbps * QUALITY_WARN_MANIFEST_BITRATE_RATIO
        if video_bitrate_kbps < expected_floor:
            issues.append(
                "bitrate de video muito abaixo da representacao de maior banda no MPD "
                f"({video_bitrate_kbps:.0f} kbps < {expected_floor:.0f} kbps)"
            )

    report = RecordingQualityReport(
        path=path,
        suspicious=bool(issues),
        issues=issues,
        duration_seconds=validation.duration,
        bitrate_kbps=quality.bitrate_kbps,
        video_bitrate_kbps=video_bitrate_kbps,
        audio_bitrate_kbps=audio_bitrate_kbps,
        video_gap_count=gap_count,
        video_max_gap_seconds=max_gap,
        audio_gap_count=audio_gap_count,
        audio_max_gap_seconds=audio_max_gap,
        has_audio=bool(getattr(validation, "has_audio", False)),
        manifest_best_video_kbps=manifest_best_kbps,
        video_width=video_width,
        video_height=video_height,
        manifest_best_video_width=manifest_width,
        manifest_best_video_height=manifest_height,
    )

    log.info(
        "Qualidade final: %s | suspicious=%s duracao=%s bitrate_total=%s bitrate_video=%s bitrate_audio=%s "
        "gaps_video=%s max_video_gap=%.1fs gaps_audio=%s max_audio_gap=%.1fs issues=%s",
        path,
        report.suspicious,
        f"{report.duration_seconds:.1f}s" if report.duration_seconds else "N/A",
        f"{report.bitrate_kbps:.0f}kbps" if report.bitrate_kbps else "N/A",
        f"{report.video_bitrate_kbps:.0f}kbps" if report.video_bitrate_kbps else "N/A",
        f"{report.audio_bitrate_kbps:.0f}kbps" if report.audio_bitrate_kbps else "N/A",
        report.video_gap_count,
        report.video_max_gap_seconds,
        report.audio_gap_count,
        report.audio_max_gap_seconds,
        "; ".join(report.issues) or "nenhum",
    )
    return report
