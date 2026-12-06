from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from live_archive.logger import get_logger
from live_archive.audio_timestamps import AUDIO_REPAIR_FILTER
from live_archive.config import (
    AUDIO_REPAIR_BITRATE_KBPS,
    AUDIO_REPAIR_ENABLED,
    QUALITY_WARN_MAX_AUDIO_GAP_SECONDS,
)

log = get_logger("media_finalizer")


@dataclass
class MediaValidation:
    path: Path
    valid: bool
    duration: float | None = None
    issues: list[str] = field(default_factory=list)
    stderr: str = ""
    video_width: int | None = None
    video_height: int | None = None
    has_video: bool = False
    has_audio: bool = False


@dataclass
class MediaQuality:
    path: Path
    validation: MediaValidation
    size_bytes: int = 0
    bitrate_kbps: float | None = None
    video_gap_count: int = 0
    video_max_gap_seconds: float = 0
    score: float = 0
    audio_gap_count: int = 0
    audio_max_gap_seconds: float = 0
    video_bitrate_kbps: float | None = None
    audio_bitrate_kbps: float | None = None


MEDIA_EXTENSIONS = {".mkv", ".mp4", ".webm", ".ts", ".flv", ".mov", ".m4v", ".aac", ".mp3"}


def probe_media_file(filepath: Path | str) -> MediaValidation:
    path = Path(filepath)
    issues: list[str] = []
    if path.suffix.lower() not in MEDIA_EXTENSIONS:
        return MediaValidation(path=path, valid=False, issues=[f"extensao nao e midia: {path.suffix}"])
    if not path.is_file():
        return MediaValidation(path=path, valid=False, issues=["arquivo nao existe"])
    if path.stat().st_size <= 0:
        return MediaValidation(path=path, valid=False, issues=["arquivo vazio"])
    if path.name.endswith(".part"):
        return MediaValidation(path=path, valid=False, issues=["arquivo parcial .part"])

    cmd = [
        "ffprobe",
        "-v",
        "warning",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except Exception as exc:
        return MediaValidation(path=path, valid=False, issues=[f"ffprobe falhou: {exc}"])

    stderr = (result.stderr or "").strip()
    if result.returncode != 0:
        issues.append(f"ffprobe retornou codigo {result.returncode}")

    duration: float | None = None
    has_video = False
    has_audio = False
    video_width: int | None = None
    video_height: int | None = None

    try:
        payload = json.loads(result.stdout or "{}")
        raw_duration = payload.get("format", {}).get("duration")
        if raw_duration not in (None, "N/A"):
            try:
                duration = float(raw_duration)
            except (TypeError, ValueError):
                duration = None

        streams = payload.get("streams", [])
        if isinstance(streams, list):
            for s in streams:
                if not isinstance(s, dict):
                    continue
                ctype = s.get("codec_type")
                if ctype == "video":
                    has_video = True
                    if video_width is None or video_height is None:
                        try:
                            width = int(s.get("width") or 0)
                            height = int(s.get("height") or 0)
                        except (TypeError, ValueError):
                            width = height = 0
                        if width > 0 and height > 0:
                            video_width, video_height = width, height
                    if duration is None:
                        s_dur = s.get("duration")
                        if s_dur not in (None, "N/A"):
                            try:
                                duration = float(s_dur)
                            except (TypeError, ValueError):
                                pass
                elif ctype == "audio":
                    has_audio = True
                    if duration is None:
                        s_dur = s.get("duration")
                        if s_dur not in (None, "N/A"):
                            try:
                                duration = float(s_dur)
                            except (TypeError, ValueError):
                                pass
            if streams and not has_video and not has_audio:
                issues.append("nenhuma stream de video ou audio encontrada")
    except Exception as exc:
        issues.append(f"nao foi possivel ler metadados: {exc}")

    if not streams and duration is None:
        issues.append("nenhuma stream de video ou audio encontrada")

    if duration is None or duration <= 0:
        issues.append("duracao ausente ou invalida")

    if "file ended prematurely" in stderr.lower() and (duration is None or duration <= 0):
        issues.append("arquivo terminou prematuramente sem duracao valida")

    return MediaValidation(
        path=path,
        valid=not issues,
        duration=duration,
        issues=issues,
        stderr=stderr,
        video_width=video_width,
        video_height=video_height,
        has_video=has_video,
        has_audio=has_audio,
    )


def is_valid_media_file(filepath: Path | str) -> bool:
    path = Path(filepath)
    if path.suffix.lower() not in MEDIA_EXTENSIONS or path.name.endswith(".part"):
        return False
    validation = probe_media_file(path)
    if not validation.valid:
        log.warning(
            "Midia invalida/suspeita: %s | problemas=%s | stderr=%s",
            validation.path,
            "; ".join(validation.issues),
            validation.stderr[-1000:],
        )
    return validation.valid


def _timestamp_gap_summary(
    filepath: Path,
    stream: str,
    threshold_seconds: float = 1.0,
    duration_seconds: float | None = None,
) -> dict:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        stream,
        "-show_packets",
        "-show_entries",
        "packet=pts_time,size",
        "-of",
        "csv=p=0",
        str(filepath),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception as exc:
        log.warning("Nao foi possivel analisar gaps de timestamp em %s (%s): %s", filepath, stream, exc)
        return {"stream": stream, "threshold_seconds": threshold_seconds, "error": str(exc)}

    if result.returncode != 0:
        log.warning("ffprobe packets falhou para %s (%s): %s", filepath, stream, (result.stderr or "")[-1000:])
        return {
            "stream": stream,
            "threshold_seconds": threshold_seconds,
            "error": (result.stderr or "").strip()[-1000:],
        }

    points: list[float] = []
    packet_bytes = 0
    for raw in (result.stdout or "").splitlines():
        fields = raw.strip().split(",")
        raw_pts = fields[0] if fields else ""
        if len(fields) > 1 and fields[1] not in ("", "N/A"):
            try:
                packet_bytes += max(0, int(fields[1]))
            except ValueError:
                pass
        if not raw_pts or raw_pts == "N/A":
            continue
        try:
            points.append(float(raw_pts))
        except ValueError:
            continue

    gaps = [(a, b, b - a) for a, b in zip(points, points[1:]) if b - a > threshold_seconds]
    biggest = sorted(gaps, key=lambda item: item[2], reverse=True)[:5]
    if gaps:
        log.warning(
            "Midia tem %d gap(s) de timestamp > %.1fs em %s. Maiores: %s",
            len(gaps),
            threshold_seconds,
            stream,
            ", ".join(f"{start:.1f}->{end:.1f} ({gap:.1f}s)" for start, end, gap in biggest),
        )
    stream_bitrate_kbps = (
        packet_bytes * 8 / duration_seconds / 1000
        if duration_seconds and duration_seconds > 0 and packet_bytes > 0
        else None
    )
    return {
        "stream": stream,
        "threshold_seconds": threshold_seconds,
        "packet_count": len(points),
        "packet_bytes": packet_bytes,
        "bitrate_kbps": stream_bitrate_kbps,
        "gap_count": len(gaps),
        "max_gap_seconds": biggest[0][2] if biggest else 0,
        "biggest_gaps": [
            {"start": start, "end": end, "gap": gap}
            for start, end, gap in biggest
        ],
    }


def _health_gap_summary(filepath: Path, stream: str, threshold_seconds: float = 1.0) -> dict | None:
    health_path = Path(str(filepath) + ".health.json")
    if not health_path.is_file():
        return None
    try:
        report = json.loads(health_path.read_text(encoding="utf-8", errors="replace") or "{}")
    except (OSError, ValueError):
        return None
    summaries = report.get("timestamp_gaps") if isinstance(report, dict) else None
    if not isinstance(summaries, list):
        return None
    for summary in summaries:
        if not isinstance(summary, dict) or summary.get("stream") != stream:
            continue
        if summary.get("error"):
            continue
        try:
            threshold = float(summary.get("threshold_seconds") or 0)
            gap_count = int(summary.get("gap_count") or 0)
            max_gap = float(summary.get("max_gap_seconds") or 0)
            packet_bytes = int(summary.get("packet_bytes") or 0)
            bitrate = summary.get("bitrate_kbps")
            bitrate_kbps = float(bitrate) if bitrate not in (None, "") else None
        except (TypeError, ValueError):
            continue
        if abs(threshold - threshold_seconds) < 0.001:
            return {
                "gap_count": gap_count,
                "max_gap_seconds": max_gap,
                "packet_bytes": packet_bytes,
                "bitrate_kbps": bitrate_kbps,
            }
    return None


def analyze_media_quality(filepath: Path | str) -> MediaQuality:
    path = Path(filepath)
    validation = probe_media_file(path)
    size_bytes = path.stat().st_size if path.exists() else 0
    duration = validation.duration or 0
    bitrate_kbps = (size_bytes * 8 / duration / 1000) if duration > 0 else None
    video_gap_count = 0
    video_max_gap_seconds = 0.0
    audio_gap_count = 0
    audio_max_gap_seconds = 0.0
    video_bitrate_kbps: float | None = None
    audio_bitrate_kbps: float | None = None

    if validation.valid:
        gap_summary = _health_gap_summary(path, "v:0")
        if gap_summary is None or gap_summary.get("bitrate_kbps") is None:
            scanned = _timestamp_gap_summary(path, "v:0", threshold_seconds=1.0, duration_seconds=duration)
            gap_summary = {**(gap_summary or {}), **scanned}
        video_gap_count = int(gap_summary.get("gap_count") or 0)
        video_max_gap_seconds = float(gap_summary.get("max_gap_seconds") or 0)
        video_bitrate_kbps = gap_summary.get("bitrate_kbps")
        if validation.has_audio:
            audio_threshold = QUALITY_WARN_MAX_AUDIO_GAP_SECONDS
            audio_summary = _health_gap_summary(path, "a:0", audio_threshold)
            if audio_summary is None or audio_summary.get("bitrate_kbps") is None:
                scanned = _timestamp_gap_summary(
                    path,
                    "a:0",
                    threshold_seconds=audio_threshold,
                    duration_seconds=duration,
                )
                audio_summary = {**(audio_summary or {}), **scanned}
            audio_gap_count = int(audio_summary.get("gap_count") or 0)
            audio_max_gap_seconds = float(audio_summary.get("max_gap_seconds") or 0)
            audio_bitrate_kbps = audio_summary.get("bitrate_kbps")

    score = 0.0
    if validation.valid:
        score += 100000.0
    else:
        score -= 100000.0

    # Prefer recordings that captured more elapsed live time, then penalize visible timestamp holes.
    score += duration * 100.0
    score -= video_gap_count * 500.0
    score -= video_max_gap_seconds * 1000.0
    score -= audio_gap_count * 500.0
    score -= audio_max_gap_seconds * 1000.0

    # Bitrate helps break ties, but it should not beat a longer/cleaner recording by itself.
    if video_bitrate_kbps:
        score += min(video_bitrate_kbps, 5000.0) / 10.0
    elif bitrate_kbps:
        score += min(bitrate_kbps, 5000.0) / 10.0

    return MediaQuality(
        path=path,
        validation=validation,
        size_bytes=size_bytes,
        bitrate_kbps=bitrate_kbps,
        video_gap_count=video_gap_count,
        video_max_gap_seconds=video_max_gap_seconds,
        score=score,
        audio_gap_count=audio_gap_count,
        audio_max_gap_seconds=audio_max_gap_seconds,
        video_bitrate_kbps=video_bitrate_kbps,
        audio_bitrate_kbps=audio_bitrate_kbps,
    )


def choose_best_media_file(candidates: list[Path | str]) -> Path | None:
    qualities = [analyze_media_quality(path) for path in candidates if Path(path).is_file()]
    if not qualities:
        return None

    for quality in qualities:
        log.info(
            "Qualidade candidata: %s | valid=%s duracao=%.1fs bitrate=%s "
            "gaps_video=%s max_video_gap=%.1fs gaps_audio=%s max_audio_gap=%.1fs score=%.1f",
            quality.path,
            quality.validation.valid,
            quality.validation.duration or 0,
            f"{quality.bitrate_kbps:.0f}kbps" if quality.bitrate_kbps else "N/A",
            quality.video_gap_count,
            quality.video_max_gap_seconds,
            quality.audio_gap_count,
            quality.audio_max_gap_seconds,
            quality.score,
        )

    best = max(qualities, key=lambda item: item.score)
    if not best.validation.valid:
        log.error("Nenhuma candidata valida para promover. Melhor tentativa: %s", best.path)
        return None

    log.info("Melhor gravacao escolhida: %s", best.path)
    return best.path


def _write_health_report(output_path: Path, validation: MediaValidation, source_path: Path) -> None:
    size_bytes = output_path.stat().st_size if output_path.exists() else 0
    duration = validation.duration or 0
    bitrate_kbps = (size_bytes * 8 / duration / 1000) if duration > 0 else None
    video_gaps_fine = _timestamp_gap_summary(
        output_path, "v:0", threshold_seconds=0.2, duration_seconds=duration
    )
    video_gaps = _timestamp_gap_summary(
        output_path, "v:0", threshold_seconds=1.0, duration_seconds=duration
    )
    audio_gaps = _timestamp_gap_summary(
        output_path,
        "a:0",
        threshold_seconds=QUALITY_WARN_MAX_AUDIO_GAP_SECONDS,
        duration_seconds=duration,
    )
    report = {
        "source": str(source_path),
        "output": str(output_path),
        "valid": validation.valid,
        "duration_seconds": duration,
        "size_bytes": size_bytes,
        "bitrate_kbps": bitrate_kbps,
        "issues": validation.issues,
        "timestamp_gaps": [
            video_gaps_fine,
            video_gaps,
            audio_gaps,
        ],
    }
    health_path = Path(str(output_path) + ".health.json")
    try:
        health_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        log.info("Relatorio de saude da gravacao salvo: %s", health_path)
    except Exception as exc:
        log.warning("Nao foi possivel salvar relatorio de saude (%s): %s", health_path, exc)


def _build_finalize_command(
    source_path: Path,
    tmp_output: Path,
    *,
    repair_audio: bool,
    audio_bitrate_kbps: int,
) -> list[str]:
    cmd = [
        "ffmpeg",
        "-y",
        "-fflags",
        "+genpts+igndts",
        "-err_detect",
        "ignore_err",
        "-i",
        str(source_path),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c:v",
        "copy",
    ]
    if repair_audio:
        cmd.extend([
            "-c:a",
            "aac",
            "-b:a",
            f"{audio_bitrate_kbps}k",
            "-af",
            AUDIO_REPAIR_FILTER,
        ])
    else:
        cmd.extend(["-c:a", "copy"])
    cmd.extend([
        "-avoid_negative_ts",
        "make_zero",
        "-max_interleave_delta",
        "0",
        str(tmp_output),
    ])
    return cmd


def finalize_recording(source: Path | str, output: Path | str | None = None, replace: bool = False) -> Path | None:
    source_path = Path(source)
    if output is None:
        output_path = source_path if replace else source_path.with_name(f"{source_path.stem}.fixed{source_path.suffix}")
    else:
        output_path = Path(output)

    if not source_path.is_file() or source_path.stat().st_size <= 0:
        log.error("Finalizacao abortada: arquivo bruto ausente/vazio: %s", source_path)
        return None

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = output_path.with_name(f"{output_path.stem}.tmp{output_path.suffix}")
    tmp_output.unlink(missing_ok=True)

    cmd = _build_finalize_command(
        source_path,
        tmp_output,
        repair_audio=AUDIO_REPAIR_ENABLED,
        audio_bitrate_kbps=AUDIO_REPAIR_BITRATE_KBPS,
    )

    log.info("Finalizando/remuxando gravacao: %s -> %s", source_path, output_path)
    log.info("Comando ffmpeg finalizador: %s", " ".join(cmd))

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        log.error("Finalizacao/remux timeout para: %s", source_path)
        tmp_output.unlink(missing_ok=True)
        return None
    except Exception as exc:
        log.error("Finalizacao/remux falhou para %s: %s", source_path, exc)
        tmp_output.unlink(missing_ok=True)
        return None

    if result.returncode != 0:
        details = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
        log.error(
            "Finalizacao/remux retornou codigo %s%s",
            result.returncode,
            f": {details[-1]}" if details else "",
        )
        tmp_output.unlink(missing_ok=True)
        return None

    codec_warnings = [
        line.strip()
        for line in (result.stderr or "").splitlines()
        if "invalid" in line.lower() or "error" in line.lower()
    ]
    if codec_warnings:
        log.warning(
            "Finalizacao concluiu com %d aviso(s) tecnico(s); diagnostico de qualidade sera salvo.",
            len(codec_warnings),
        )

    validation = probe_media_file(tmp_output)
    if not validation.valid:
        log.error(
            "Arquivo finalizado nao passou na validacao: %s | problemas=%s",
            tmp_output,
            "; ".join(validation.issues),
        )
        tmp_output.unlink(missing_ok=True)
        return None

    tmp_output.replace(output_path)
    log.info("Arquivo final validado: %s (duracao %.1fs)", output_path, validation.duration or 0)
    _write_health_report(output_path, validation, source_path)
    return output_path
