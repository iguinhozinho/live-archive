from __future__ import annotations

import json
import re
import subprocess
import shutil
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from live_archive.config import (
    DOWNLOAD_DIR,
    DASH_SEGMENT_CAPTURE_ENABLED,
    DASH_SEGMENT_END_IDLE_SECONDS,
    DASH_SEGMENT_POLL_INTERVAL_SECONDS,
    DASH_SEGMENT_PREROLL_SECONDS,
    RECORDING_CONTAINER,
    RECORDING_PROGRESS_MIN_KBPS,
    RECORDING_PROGRESS_WARN_AFTER_SECONDS,
    TARGETS,
    YTDLP_COOKIES_FILE,
    YTDLP_COOKIES_FROM_BROWSER,
    YTDLP_DOWNLOADER_ARGS,
    YTDLP_FORMAT,
    YTDLP_STALL_CHECK_SECONDS,
    YTDLP_STALL_TIMEOUT_SECONDS,
    ensure_directories,
    has_ytdlp_cookie_file,
)
from live_archive.logger import get_logger
from live_archive.redaction import sanitize_sensitive_text
from live_archive.manifest_analyzer import write_mpd_analysis
from live_archive.dash_segment_capture import record_live_mpd
from live_archive.media_finalizer import (
    choose_best_media_file,
    finalize_recording,
    is_valid_media_file as finalizer_is_valid_media_file,
)

log = get_logger("downloader")
MEDIA_EXTENSIONS = {".mkv", ".mp4", ".webm"}


def _probe_media_file(filepath: Path) -> bool:
    return finalizer_is_valid_media_file(filepath)


def _is_valid_media_file(filepath: Path) -> bool:
    return _probe_media_file(filepath)


def is_valid_media_file(filepath: Path | str) -> bool:
    """Valida se o arquivo final parece uma midia reproduzivel."""
    return _is_valid_media_file(Path(filepath))


def _looks_like_media_artifact(filepath: Path) -> bool:
    return filepath.is_file() and filepath.stat().st_size > 0 and filepath.suffix.lower() in MEDIA_EXTENSIONS


def _recover_part_file(part_file: Path) -> Optional[Path]:
    if not part_file.exists() or part_file.stat().st_size <= 0:
        return None

    base_name = part_file.name[:-5] if part_file.name.endswith(".part") else part_file.name
    base_path = part_file.with_name(base_name)
    if base_path.suffix.lower() not in {".mkv", ".mp4", ".webm"}:
        base_path = base_path.with_suffix(".mkv")

    output_file = base_path
    if output_file == part_file:
        output_file = part_file.with_name(f"{part_file.stem}_recovered.mp4")

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(part_file),
        "-c",
        "copy",
        str(output_file),
    ]

    log.warning("Tentando recuperar arquivo parcial: %s -> %s", part_file, output_file)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            log.error("ffmpeg recovery falhou (code %s): %s", result.returncode, (result.stderr or "")[-1000:])
            return None
        if result.stderr:
            log.info("ffmpeg recovery stderr: %s", result.stderr[-1000:])
    except subprocess.TimeoutExpired:
        log.error("ffmpeg recovery timeout (5 min) para: %s", part_file)
        return None
    except Exception as exc:
        log.error("Falha ao recuperar .part com ffmpeg: %s", exc)
        return None

    if _is_valid_media_file(output_file):
        log.info("Arquivo parcial recuperado com sucesso: %s", output_file)
        try:
            part_file.unlink(missing_ok=True)
        except Exception as exc:
            log.warning("Nao foi possivel remover arquivo .part apos recuperacao (%s): %s", part_file, exc)
        return output_file

    log.error("ffmpeg terminou mas nao gerou arquivo recuperado valido: %s", output_file)
    return None


def _find_download_result(username: str, timestamp: str) -> Optional[Path]:
    candidates = [
        f
        for f in DOWNLOAD_DIR.glob(f"{username}_live_{timestamp}.*")
        if f.is_file() and (f.name.endswith(".part") or f.suffix.lower() in MEDIA_EXTENSIONS)
    ]
    final_files = [f for f in candidates if _is_valid_media_file(f)]
    if final_files:
        return max(final_files, key=lambda p: p.stat().st_mtime)

    part_files = [f for f in candidates if f.name.endswith(".part")]
    for part_file in sorted(part_files, key=lambda p: p.stat().st_mtime, reverse=True):
        recovered = _recover_part_file(part_file)
        if recovered:
            return recovered

    return None


def _find_raw_download_result(username: str, timestamp: str) -> Optional[Path]:
    candidates = [
        f
        for f in DOWNLOAD_DIR.glob(f"{username}_live_{timestamp}.*")
        if _looks_like_media_artifact(f) and ".tmp" not in f.name
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _quarantine_invalid_artifacts(username: str, timestamp: str) -> None:
    failed_dir = DOWNLOAD_DIR / "failed"
    candidates = [f for f in DOWNLOAD_DIR.glob(f"{username}_live_{timestamp}.*") if f.is_file()]
    for path in candidates:
        if path.name.endswith(".part"):
            continue
        if path.suffix.lower() not in MEDIA_EXTENSIONS:
            continue
        if _is_valid_media_file(path):
            continue

        failed_dir.mkdir(parents=True, exist_ok=True)
        destination = failed_dir / f"{path.name}.invalid"
        counter = 1
        while destination.exists():
            destination = failed_dir / f"{path.name}.invalid.{counter}"
            counter += 1

        try:
            path.replace(destination)
            log.warning("Arquivo invalido/zerado movido para quarentena: %s -> %s", path, destination)
        except Exception as exc:
            log.warning("Nao foi possivel mover arquivo invalido para quarentena (%s): %s", path, exc)


def _log_process_tail(label: str, output: str | None) -> None:
    if not output:
        return

    diagnostics = _extract_process_diagnostics(output)
    if diagnostics:
        log.warning("%s: %s", label, " | ".join(diagnostics))


_PROCESS_DIAGNOSTIC_RE = re.compile(
    r"\b(?:warning|warnings|error|errors|failed|failure|fatal|invalid|unable|denied|forbidden|timeout|timed\s*out|"
    r"refused|reset|broken\s+pipe|non[- ]?monoton(?:ous|ically)|http\s*[45]\d\d)\b|"
    r"moov\s+atom\s+not\s+found|could\s+not\s+(?:open|write|find)|server\s+returned|"
    r"unexpected\s+eof",
    re.IGNORECASE,
)
_PROCESS_PROGRESS_RE = re.compile(
    r"^\s*(?:frame\s*=|last\s+message\s+repeated|\[out#|"
    r"(?:video|audio|subtitle|data):\s+\d+)|"
    r"^\s*(?:fps|q|size|time|bitrate|speed)\s*=",
    re.IGNORECASE,
)


def _extract_process_diagnostics(output: str, *, max_lines: int = 6, max_line_chars: int = 240) -> list[str]:
    safe_output = sanitize_sensitive_text(output)
    diagnostics: list[str] = []
    for raw_line in safe_output.replace("\r", "\n").splitlines():
        line = raw_line.strip()
        if not line or _PROCESS_PROGRESS_RE.search(line) or not _PROCESS_DIAGNOSTIC_RE.search(line):
            continue
        if line not in diagnostics:
            diagnostics.append(line[:max_line_chars])
    return diagnostics[-max_lines:]


def _log_file_tail(label: str, filepath: Path, max_chars: int = 2000) -> None:
    if not filepath.is_file():
        return
    try:
        text = filepath.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        log.warning("Nao foi possivel ler log %s (%s): %s", label, filepath, exc)
        return

    safe_text = sanitize_sensitive_text(text)
    if safe_text != text:
        try:
            filepath.write_text(safe_text, encoding="utf-8")
        except OSError:
            log.error("Nao foi possivel remover dados sensiveis do log %s", filepath.name)
    tail = safe_text.strip()[-max_chars:]
    if not tail:
        return

    diagnostics = _extract_process_diagnostics(tail)
    if diagnostics:
        log.warning(
            "%s: %s diagnostico(s); log completo em %s | %s",
            label,
            len(diagnostics),
            filepath.name,
            " | ".join(diagnostics),
        )
    else:
        try:
            size_kb = filepath.stat().st_size / 1024
        except OSError:
            size_kb = 0
        log.info("%s: log tecnico em %s (%.0f KB; sem erro reconhecido)", label, filepath.name, size_kb)


def _media_progress_snapshot(watch_dir: Path, watch_prefix: str) -> tuple[int, float]:
    total_size = 0
    newest_mtime = 0.0
    for path in watch_dir.glob(f"{watch_prefix}*"):
        if not path.is_file():
            continue
        if path.name.endswith(".part") or path.suffix.lower() in MEDIA_EXTENSIONS:
            try:
                stat = path.stat()
            except OSError:
                continue
            total_size += stat.st_size
            newest_mtime = max(newest_mtime, stat.st_mtime)
    return total_size, newest_mtime


def _write_progress_report(progress_path: Path | None, payload: dict) -> None:
    if not progress_path:
        return
    try:
        progress_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        log.warning("Nao foi possivel salvar progresso da gravacao (%s): %s", progress_path, exc)


def _read_ffmpeg_media_time_us(progress_path: Path | None) -> int | None:
    if not progress_path:
        return None
    try:
        with progress_path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            tail = handle.read().decode("ascii", errors="ignore")
    except OSError:
        return None

    values = re.findall(r"^out_time_us=(-?\d+)\r?$", tail, re.MULTILINE)
    if not values:
        values = re.findall(r"^out_time_ms=(-?\d+)\r?$", tail, re.MULTILINE)
    return int(values[-1]) if values else None


def _terminate_process(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=30)
    except Exception:
        process.kill()
        process.wait()
    # No Windows, handles herdados de stdout/stderr podem demorar um instante
    # para serem liberados apos encerrar o processo filho.
    time.sleep(0.1)


def _run_recorder_process(
    cmd: list[str],
    debug_log_path: Path | None = None,
    watch_dir: Path | None = None,
    watch_prefix: str | None = None,
    progress_path: Path | None = None,
    ffmpeg_progress_path: Path | None = None,
    process_label: str = "gravador",
) -> bool:
    log_handle = None
    if debug_log_path:
        try:
            log_handle = debug_log_path.open("w", encoding="utf-8")
            safe_cmd = [sanitize_sensitive_text(arg) for arg in cmd]
            log_handle.write("$ " + " ".join(safe_cmd) + "\n\n")
            log_handle.flush()
        except Exception as exc:
            log.warning("Nao foi possivel salvar log completo do %s (%s): %s", process_label, debug_log_path, exc)

    try:
        process = subprocess.Popen(
            cmd,
            stdout=log_handle or subprocess.DEVNULL,
            stderr=subprocess.STDOUT if log_handle else subprocess.DEVNULL,
            text=True,
        )
    except Exception as exc:
        if log_handle:
            log_handle.close()
        log.error("Falha ao iniciar %s: %s", process_label, exc)
        return False

    last_progress_at = time.monotonic()
    last_file_progress_at = last_progress_at
    last_media_progress_at = last_progress_at
    last_snapshot: tuple[int, float] | None = None
    last_media_time_us: int | None = None
    last_warning_at = 0.0
    last_stall_warning_at = 0.0
    started_monotonic = time.monotonic()
    progress_report = {
        "command": [sanitize_sensitive_text(arg) for arg in cmd],
        "watch_dir": str(watch_dir) if watch_dir else None,
        "watch_prefix": watch_prefix,
        "started_at_unix": time.time(),
        "samples": [],
        "warnings": [],
        "returncode": None,
    }
    stall_timeout = max(0, YTDLP_STALL_TIMEOUT_SECONDS)
    check_interval = max(1, YTDLP_STALL_CHECK_SECONDS)
    progress_warn_after = max(0, RECORDING_PROGRESS_WARN_AFTER_SECONDS)
    progress_min_kbps = max(0.0, RECORDING_PROGRESS_MIN_KBPS)

    try:
        while True:
            returncode = process.poll()
            if returncode is not None:
                break

            if watch_dir and watch_prefix:
                snapshot = _media_progress_snapshot(watch_dir, watch_prefix)
                now = time.monotonic()
                snapshot_changed = last_snapshot is None or snapshot != last_snapshot
                if snapshot_changed:
                    last_file_progress_at = now

                elapsed = max(time.monotonic() - started_monotonic, 0.001)
                total_size = snapshot[0]
                avg_kbps = total_size * 8 / elapsed / 1000
                progress_report["samples"].append(
                    {
                        "elapsed_seconds": round(elapsed, 3),
                        "total_size_bytes": total_size,
                        "avg_kbps": round(avg_kbps, 3),
                        "newest_mtime": snapshot[1],
                    }
                )
                _write_progress_report(progress_path, progress_report)

                if (
                    total_size > 0
                    and progress_min_kbps > 0
                    and elapsed >= progress_warn_after
                    and avg_kbps < progress_min_kbps
                    and time.monotonic() - last_warning_at >= max(60, progress_warn_after)
                ):
                    warning = (
                        f"taxa media baixa durante gravacao: {avg_kbps:.0f} kbps "
                        f"< {progress_min_kbps:.0f} kbps apos {elapsed:.0f}s"
                    )
                    progress_report["warnings"].append(
                        {
                            "elapsed_seconds": round(elapsed, 3),
                            "avg_kbps": round(avg_kbps, 3),
                            "message": warning,
                        }
                    )
                    _write_progress_report(progress_path, progress_report)
                    log.warning(warning)
                    last_warning_at = time.monotonic()

                media_time_us = _read_ffmpeg_media_time_us(ffmpeg_progress_path)
                media_progressed = False
                if ffmpeg_progress_path:
                    if media_time_us is not None and media_time_us > 0 and (
                        last_media_time_us is None or media_time_us > last_media_time_us
                    ):
                        last_media_time_us = media_time_us
                        media_progressed = True
                    elif (
                        media_time_us is not None
                        and last_media_time_us is not None
                        and media_time_us < last_media_time_us
                    ):
                        # Rebase after a timestamp reset; the new media timeline must then advance.
                        last_media_time_us = media_time_us
                        media_progressed = True
                    if media_progressed:
                        last_media_progress_at = now
                    if snapshot_changed or media_progressed:
                        last_progress_at = now
                    progress_report["ffmpeg_media_time_us"] = last_media_time_us
                    if last_media_time_us is not None:
                        media_stalled_seconds = now - last_media_progress_at
                        progress_report["media_progress_stalled_seconds"] = round(media_stalled_seconds, 1)
                        warning_after = max(check_interval, min(60, stall_timeout)) if stall_timeout else 0
                        if (
                            snapshot_changed
                            and warning_after
                            and media_stalled_seconds >= warning_after
                            and now - last_stall_warning_at >= max(60, stall_timeout)
                        ):
                            warning = (
                                f"timestamp de midia do FFmpeg sem avancar ha {media_stalled_seconds:.0f}s; "
                                "arquivo continua crescendo, captura preservada"
                            )
                            progress_report["warnings"].append(
                                {
                                    "elapsed_seconds": round(elapsed, 3),
                                    "ffmpeg_media_time_us": last_media_time_us,
                                    "total_size_bytes": total_size,
                                    "message": warning,
                                }
                            )
                            _write_progress_report(progress_path, progress_report)
                            log.warning(
                                "%s: arquivo continua crescendo, mas o timestamp de midia do FFmpeg nao avanca ha %.0fs; mantendo a captura e monitorando o arquivo.",
                                process_label,
                                media_stalled_seconds,
                            )
                            last_stall_warning_at = now
                elif snapshot_changed:
                    last_progress_at = now

                progress_report["file_progress_stalled_seconds"] = round(now - last_file_progress_at, 1)

                last_snapshot = snapshot
                if stall_timeout > 0 and now - last_progress_at > stall_timeout:
                    stall_detail = (
                        "timestamp de midia do FFmpeg"
                        if ffmpeg_progress_path and last_media_time_us is not None
                        else "arquivo de midia"
                    )
                    log.error(
                        "%s parece travado: sem progresso de %s por %ss. Encerrando processo para recuperar o arquivo.",
                        process_label,
                        stall_detail,
                        stall_timeout,
                    )
                    if log_handle:
                        log_handle.write(
                            f"\n== watchdog ==\nsem progresso de {stall_detail} por {stall_timeout}s; processo encerrado\n"
                        )
                        log_handle.flush()
                    _terminate_process(process)
                    progress_report["stalled"] = True
                    progress_report["returncode"] = process.returncode
                    progress_report["ended_at_unix"] = time.time()
                    _write_progress_report(progress_path, progress_report)
                    return False

            time.sleep(check_interval)
    finally:
        progress_report["returncode"] = process.returncode
        progress_report["ended_at_unix"] = time.time()
        _write_progress_report(progress_path, progress_report)
        if log_handle:
            log_handle.write(f"\n== returncode ==\n{process.returncode}\n")
            log_handle.close()
        if ffmpeg_progress_path:
            ffmpeg_progress_path.unlink(missing_ok=True)

    if debug_log_path:
        _log_file_tail(f"{process_label} log", debug_log_path)
    if process.returncode != 0:
        log.error("%s falhou com codigo %s", process_label, process.returncode)
        return False
    return True


def _run_ytdlp(
    cmd: list[str],
    debug_log_path: Path | None = None,
    watch_dir: Path | None = None,
    watch_prefix: str | None = None,
    progress_path: Path | None = None,
) -> bool:
    return _run_recorder_process(
        cmd,
        debug_log_path=debug_log_path,
        watch_dir=watch_dir,
        watch_prefix=watch_prefix,
        progress_path=progress_path,
        process_label="yt-dlp",
    )


def _run_ffmpeg_direct(
    cmd: list[str],
    debug_log_path: Path | None = None,
    watch_dir: Path | None = None,
    watch_prefix: str | None = None,
    progress_path: Path | None = None,
    ffmpeg_progress_path: Path | None = None,
) -> bool:
    return _run_recorder_process(
        cmd,
        debug_log_path=debug_log_path,
        watch_dir=watch_dir,
        watch_prefix=watch_prefix,
        progress_path=progress_path,
        ffmpeg_progress_path=ffmpeg_progress_path,
        process_label="ffmpeg direto",
    )


def _select_manifest_streams(manifest_url: str) -> tuple[int | None, int | None]:
    """Select the best video and audio representations by ffprobe stream index."""
    headers = "User-Agent: Mozilla/5.0\r\nReferer: https://www.instagram.com/\r\n"
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-rw_timeout", "8000000", "-headers", headers,
             "-show_entries",
             "stream=index,codec_type,width,height,bit_rate,sample_rate,channels:"
             "stream_tags=id,variant_bitrate,language:stream_disposition=default",
             "-of", "json", manifest_url],
            capture_output=True, text=True, timeout=12, check=True,
        )
        streams = json.loads(result.stdout).get("streams", [])

        def parsed_bitrate(value: object) -> int:
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        videos = [s for s in streams if s.get("codec_type") == "video"
                  and isinstance(s.get("index"), int) and (s.get("width") or 0) > 0
                  and (s.get("height") or 0) > 0]
        if videos:
            has_advertised_bandwidth = any(
                parsed_bitrate((stream.get("tags") or {}).get("variant_bitrate")) > 0
                for stream in videos
            )

            def selection_key(stream: dict) -> tuple[int, int, int, int, int]:
                tags = stream.get("tags") or {}
                advertised_bitrate = parsed_bitrate(tags.get("variant_bitrate"))
                measured_bitrate = parsed_bitrate(stream.get("bit_rate"))
                selected_bandwidth = advertised_bitrate if has_advertised_bandwidth else measured_bitrate
                return (
                    selected_bandwidth,
                    stream["width"] * stream["height"],
                    stream["height"],
                    stream["width"],
                    measured_bitrate,
                )

            best = max(videos, key=selection_key)
            tags = best.get("tags") or {}
            log.info(
                "Variante selecionada via ffprobe: stream=%s representation=%s resolucao=%sx%s "
                "banda_mpd=%s bps bitrate_detectado=%s bps",
                best["index"],
                tags.get("id") or "desconhecido",
                best["width"],
                best["height"],
                tags.get("variant_bitrate") or "desconhecido",
                best.get("bit_rate") or "desconhecido",
            )
            video_index = best["index"]
        else:
            video_index = None

        audios = [s for s in streams if s.get("codec_type") == "audio"
                  and isinstance(s.get("index"), int)]
        audio_index = None
        if audios:
            def audio_selection_key(stream: dict) -> tuple[int, int, int, int, int]:
                tags = stream.get("tags") or {}
                disposition = stream.get("disposition") or {}
                return (
                    parsed_bitrate(tags.get("variant_bitrate")),
                    parsed_bitrate(stream.get("bit_rate")),
                    int(disposition.get("default") or 0),
                    parsed_bitrate(stream.get("sample_rate")),
                    parsed_bitrate(stream.get("channels")),
                )

            best_audio = max(audios, key=audio_selection_key)
            audio_index = best_audio["index"]
            audio_tags = best_audio.get("tags") or {}
            log.info(
                "Faixa de audio selecionada via ffprobe: stream=%s representation=%s idioma=%s "
                "banda_mpd=%s bps bitrate_detectado=%s bps canais=%s sample_rate=%s",
                audio_index,
                audio_tags.get("id") or "desconhecido",
                audio_tags.get("language") or "desconhecido",
                audio_tags.get("variant_bitrate") or "desconhecido",
                best_audio.get("bit_rate") or "desconhecido",
                best_audio.get("channels") or "desconhecido",
                best_audio.get("sample_rate") or "desconhecido",
            )
        return video_index, audio_index
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        log.warning("Nao foi possivel identificar variantes do manifest (%s); usando primeiros fluxos.", type(exc).__name__)
    return None, None


def _select_video_stream(manifest_url: str) -> int | None:
    """Compatibility helper for callers that only need the selected video."""
    return _select_manifest_streams(manifest_url)[0]


def _ffmpeg_direct_command(
    manifest_url: str,
    output_path: Path,
    video_index: int | None = None,
    progress_path: Path | None = None,
    audio_index: int | None = None,
) -> list[str]:
    headers = (
        "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36\r\n"
        "Referer: https://www.instagram.com/\r\n"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-rw_timeout",
        "20000000",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_on_network_error",
        "1",
        "-reconnect_on_http_error",
        "408,429,500,502,503,504",
        "-reconnect_delay_max",
        "5",
        "-fflags",
        "+genpts+discardcorrupt",
        "-headers",
        headers,
        "-i",
        manifest_url,
        "-map",
        f"0:{video_index}" if video_index is not None else "0:v:0",
        "-map",
        f"0:{audio_index}?" if audio_index is not None else "0:a:0?",
        "-c",
        "copy",
        "-max_interleave_delta",
        "0",
        "-flush_packets",
        "1",
        "-f",
        "matroska",
        str(output_path),
    ]
    if progress_path:
        cmd[cmd.index("-rw_timeout"):cmd.index("-rw_timeout")] = [
            "-stats_period",
            "15",
            "-progress",
            str(progress_path),
        ]
    return cmd


def _start_secondary_ffmpeg_recorder(manifest_url: str, output_path: Path, log_path: Path) -> subprocess.Popen | None:
    video_index, audio_index = _select_manifest_streams(manifest_url)
    cmd = _ffmpeg_direct_command(manifest_url, output_path, video_index, audio_index=audio_index)
    log.info("Iniciando gravador secundario ffmpeg: %s", output_path)
    safe_command = " ".join(sanitize_sensitive_text(arg) for arg in cmd)
    log.info("Comando secundario: %s", safe_command)

    try:
        log_file = log_path.open("w", encoding="utf-8")
        try:
            log_file.write("$ " + safe_command + "\n\n")
            log_file.flush()
            return subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, text=True)
        finally:
            log_file.close()
    except Exception as exc:
        log.warning("Nao foi possivel iniciar gravador secundario ffmpeg: %s", exc)
        try:
            log_path.write_text(f"Falha ao iniciar ffmpeg secundario: {exc}\n", encoding="utf-8")
        except Exception:
            pass
        return None


def _wait_secondary_recorder(
    process: subprocess.Popen,
    log_path: Path,
    grace_seconds: int = 15,
) -> bool:
    try:
        returncode = process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        log.info(
            "Encerrando gravador secundario ffmpeg apos termino do download primario (grace period %ss)...",
            grace_seconds,
        )
        process.terminate()
        try:
            returncode = process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            log.warning("Gravador secundario nao respondeu ao terminate; enviando kill.")
            process.kill()
            try:
                returncode = process.wait(timeout=5)
            except Exception:
                returncode = process.poll()
        except Exception as exc:
            log.warning("Erro ao aguardar terminate do gravador secundario: %s", exc)
            returncode = process.poll()
    except Exception as exc:
        log.warning("Nao foi possivel aguardar gravador secundario: %s", exc)
        return False

    try:
        with log_path.open("a", encoding="utf-8") as log_file:
            log_file.write(f"\n== returncode ==\n{returncode}\n")
    except Exception as exc:
        log.warning("Nao foi possivel salvar log do gravador secundario (%s): %s", log_path, exc)

    _log_file_tail("ffmpeg secundario log", log_path)
    if returncode not in (0, 255, -15, 1):
        log.warning("Gravador secundario terminou com codigo %s", returncode)
        return False
    return True


def _save_manifest_snapshot(manifest_url: str, destination: Path) -> None:
    if not manifest_url.startswith(("http://", "https://")):
        return

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Referer": "https://www.instagram.com/",
    }
    request = urllib.request.Request(manifest_url, headers=headers)

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = response.read()
        if not payload:
            log.warning("Manifest MPD retornou vazio: %s", manifest_url)
            return
        destination.write_bytes(payload)
        log.info("Snapshot do manifest MPD salvo: %s (%d bytes)", destination, len(payload))
        write_mpd_analysis(destination)
    except Exception as exc:
        log.warning("Nao foi possivel salvar snapshot do manifest MPD: %s", exc)


def _ytdlp_command_prefix() -> list[str]:
    if shutil.which("yt-dlp"):
        return ["yt-dlp"]
    return [sys.executable, "-m", "yt_dlp"]


def _health_path(path: Path) -> Path:
    return Path(str(path) + ".health.json")


def _move_to_alternates(path: Path, reason: str) -> None:
    if not path.exists():
        return

    alternates_dir = DOWNLOAD_DIR / "alternates"
    alternates_dir.mkdir(parents=True, exist_ok=True)
    destination = alternates_dir / f"{path.stem}.{reason}{path.suffix}"
    counter = 1
    while destination.exists():
        destination = alternates_dir / f"{path.stem}.{reason}.{counter}{path.suffix}"
        counter += 1

    try:
        path.replace(destination)
        log.info("Gravacao alternativa preservada: %s -> %s", path, destination)
        health = _health_path(path)
        if health.exists():
            health.replace(_health_path(destination))
    except Exception as exc:
        log.warning("Nao foi possivel mover gravacao alternativa (%s): %s", path, exc)


def _promote_recording(candidate: Path, final_path: Path) -> Path:
    if candidate == final_path:
        return final_path

    if final_path.exists():
        _move_to_alternates(final_path, "alternate")

    candidate_health = _health_path(candidate)
    final_path.unlink(missing_ok=True)
    candidate.replace(final_path)
    if candidate_health.exists():
        candidate_health.replace(_health_path(final_path))
    log.info("Gravacao promovida para arquivo final: %s -> %s", candidate, final_path)
    return final_path


def _finalize_secondary_recording(raw_path: Path, final_path: Path) -> Path | None:
    if not raw_path.exists() or raw_path.stat().st_size <= 0:
        log.warning("Gravador secundario nao gerou arquivo bruto util: %s", raw_path)
        return None

    log.info("Finalizando gravacao secundaria: %s", raw_path)
    finalized = finalize_recording(raw_path, final_path)
    if finalized:
        raw_path.unlink(missing_ok=True)
        return finalized

    log.error("Finalizacao da gravacao secundaria falhou. Bruto mantido: %s", raw_path)
    return None


def _remove_finalized_source(raw_path: Path, finalized_path: Path) -> None:
    if raw_path == finalized_path:
        return
    try:
        raw_path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Arquivo bruto validado nao pode ser removido (%s): %s", raw_path.name, exc)


def _start_secondary_from_resolver(
    manifest_resolver: Callable[[], str | None],
    manifest_snapshot_path: Path,
    secondary_raw_path: Path,
    secondary_log_path: Path,
    stop_event: threading.Event,
    holder: dict[str, subprocess.Popen | None],
) -> None:
    try:
        resolved_manifest = manifest_resolver()
    except Exception as exc:
        log.warning("Resolucao paralela de manifest falhou: %s", exc)
        return

    if stop_event.is_set():
        return

    if not resolved_manifest or not str(resolved_manifest).startswith(("http://", "https://")):
        log.info("Resolucao paralela de manifest nao encontrou URL util.")
        return

    manifest_url = str(resolved_manifest)
    log.info("Resolucao paralela encontrou manifest; iniciando gravador secundario.")
    _save_manifest_snapshot(manifest_url, manifest_snapshot_path)
    if stop_event.is_set():
        return
    holder["process"] = _start_secondary_ffmpeg_recorder(
        manifest_url,
        secondary_raw_path,
        secondary_log_path,
    )


def download_live(
    username: str | None = None,
    manifest_url: Optional[str] = None,
    manifest_resolver: Callable[[], str | None] | None = None,
    allow_profile_fallback: bool = True,
) -> Optional[str]:
    """
    Inicia o download da live via yt-dlp.
    Retorna o caminho final do arquivo baixado ou None.
    """
    if username is None:
        username = TARGETS[0] if TARGETS else "unknown"
    ensure_directories()
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    container = RECORDING_CONTAINER if RECORDING_CONTAINER in {"mkv", "mp4", "webm"} else "mkv"
    final_path = DOWNLOAD_DIR / f"{username}_live_{timestamp}.{container}"
    direct_raw_path = DOWNLOAD_DIR / f"{username}_live_{timestamp}.raw.mkv"
    output_template = DOWNLOAD_DIR / f"{username}_live_{timestamp}.raw.%(ext)s"
    debug_log_path = DOWNLOAD_DIR / f"{username}_live_{timestamp}.ytdlp.log"
    ffmpeg_log_path = DOWNLOAD_DIR / f"{username}_live_{timestamp}.ffmpeg.log"
    manifest_snapshot_path = DOWNLOAD_DIR / f"{username}_live_{timestamp}.mpd"
    progress_path = DOWNLOAD_DIR / f"{username}_live_{timestamp}.progress.json"
    ffmpeg_progress_path = DOWNLOAD_DIR / f"{username}_live_{timestamp}.ffmpeg-progress.txt"
    profile_url = f"https://www.instagram.com/{username}/"
    urls = []
    if manifest_url and manifest_url.startswith(("http://", "https://")):
        _save_manifest_snapshot(manifest_url, manifest_snapshot_path)
    elif manifest_resolver:
        log.info("Resolvendo manifest antes da gravacao para usar captura direta por ffmpeg.")
        try:
            resolved_manifest = manifest_resolver()
        except Exception as exc:
            log.warning("Resolucao de manifest falhou; usando fallback pelo perfil: %s", exc)
            resolved_manifest = None

        if resolved_manifest and str(resolved_manifest).startswith(("http://", "https://")):
            manifest_url = str(resolved_manifest)
            _save_manifest_snapshot(manifest_url, manifest_snapshot_path)
    if manifest_url and manifest_url.startswith(("http://", "https://")):
        urls.append(("manifest", manifest_url))
    if allow_profile_fallback:
        urls.append(("profile", profile_url))

    command_prefix = _ytdlp_command_prefix()
    base_cmd = [
        *command_prefix,
        "--no-progress",
        "--downloader",
        "ffmpeg",
        "--hls-use-mpegts",
        "--no-part",
        "--no-continue",
        "--force-overwrites",
        "--wait-for-video", "30",
        "--remux-video",
        container,
        "--merge-output-format",
        container,
        "--retries",
        "15",
        "--fragment-retries",
        "15",
        "--retry-sleep", "extractor:5",
        "--retry-sleep", "http:5",
        "--retry-sleep", "fragment:5",
        "--socket-timeout",
        "30",
        "--extractor-retries", "5",
        "-o",
        str(output_template),
    ]

    if YTDLP_FORMAT:
        base_cmd[len(command_prefix):len(command_prefix)] = ["-f", YTDLP_FORMAT]

    if YTDLP_DOWNLOADER_ARGS:
        base_cmd[len(command_prefix):len(command_prefix)] = ["--downloader-args", YTDLP_DOWNLOADER_ARGS]

    if YTDLP_COOKIES_FROM_BROWSER:
        base_cmd[len(command_prefix):len(command_prefix)] = ["--cookies-from-browser", YTDLP_COOKIES_FROM_BROWSER]
    elif has_ytdlp_cookie_file():
        base_cmd[len(command_prefix):len(command_prefix)] = ["--cookies", str(YTDLP_COOKIES_FILE)]
    else:
        log.warning(
            "Cookies do yt-dlp nao configurados. Defina YTDLP_COOKIES_FROM_BROWSER ou um arquivo valido em %s",
            YTDLP_COOKIES_FILE,
        )

    log.info("Iniciando download da live de @%s", username)
    if not urls:
        log.error("Nenhuma origem de download permitida; URL de manifest indisponivel e fallback de perfil desativado.")
        return None
    primary_candidate: Path | None = None
    direct_candidate: Path | None = None
    primary_finalization_failed = False

    if DASH_SEGMENT_CAPTURE_ENABLED and manifest_url and manifest_url.startswith(("http://", "https://")):
        segment_output_dir = DOWNLOAD_DIR / "segments"
        segment_output_path = segment_output_dir / f"{username}_live_{timestamp}.raw.mkv"
        log.info(
            "Tentando captura por segmentos DASH alinhados (pre-roll ate %ss).",
            DASH_SEGMENT_PREROLL_SECONDS,
        )
        segment_capture = record_live_mpd(
            manifest_url,
            segment_output_path,
            max_preroll_seconds=DASH_SEGMENT_PREROLL_SECONDS,
            poll_interval_seconds=DASH_SEGMENT_POLL_INTERVAL_SECONDS,
            end_idle_seconds=DASH_SEGMENT_END_IDLE_SECONDS,
        )
        if segment_capture.path and segment_capture.path.is_file():
            log.info(
                "Download bruto DASH concluido: pares reportados em %s; iniciando validacao/remux.",
                segment_capture.report_path.name if segment_capture.report_path else "relatorio ausente",
            )
            finalized = finalize_recording(segment_capture.path, final_path)
            if finalized:
                _remove_finalized_source(segment_capture.path, finalized)
                log.info("Captura DASH validada e finalizada: %s", finalized.name)
                return str(_promote_recording(finalized, final_path))

            log.error(
                "Finalizacao da captura DASH falhou; bruto e relatorio preservados em %s.",
                segment_capture.path.parent,
            )
            primary_finalization_failed = True
        else:
            if segment_capture.started:
                log.warning(
                    "Captura DASH por segmentos nao produziu arquivo final (%s); tentando FFmpeg direto. Artefatos, se houver, foram preservados.",
                    segment_capture.reason,
                )
                primary_finalization_failed = True
            else:
                log.info(
                    "Manifest DASH nao suportado pela captura segmentada (%s); usando FFmpeg direto.",
                    segment_capture.reason,
                )

    if manifest_url and manifest_url.startswith(("http://", "https://")):
        video_index, audio_index = _select_manifest_streams(manifest_url)
        cmd = _ffmpeg_direct_command(
            manifest_url,
            direct_raw_path,
            video_index,
            ffmpeg_progress_path,
            audio_index=audio_index,
        )
        log.info("Tentando captura direta via manifest: %s", sanitize_sensitive_text(manifest_url))
        log.info("Comando ffmpeg direto: %s", sanitize_sensitive_text(" ".join(cmd)))
        ok = _run_ffmpeg_direct(
            cmd,
            ffmpeg_log_path,
            watch_dir=DOWNLOAD_DIR,
            watch_prefix=f"{username}_live_{timestamp}",
            progress_path=progress_path,
            ffmpeg_progress_path=ffmpeg_progress_path,
        )
        if direct_raw_path.exists() and direct_raw_path.stat().st_size > 0:
            raw_size_mb = direct_raw_path.stat().st_size / (1024 * 1024)
            if ok:
                log.info("Download bruto concluido via ffmpeg direto: %s (%.1f MB)", direct_raw_path.name, raw_size_mb)
                finalized = finalize_recording(direct_raw_path, final_path)
                if finalized:
                    final_size_mb = finalized.stat().st_size / (1024 * 1024)
                    log.info("Arquivo final validado apos remux: %s (%.1f MB)", finalized, final_size_mb)
                    _remove_finalized_source(direct_raw_path, finalized)
                    return str(_promote_recording(finalized, final_path))

                log.error(
                    "Finalizacao/remux do ffmpeg direto falhou. Arquivo bruto mantido para reparo manual: %s",
                    direct_raw_path,
                )
                primary_finalization_failed = True
            else:
                log.warning(
                    "ffmpeg direto encerrou sem sucesso; preservando o trecho valido e tentando fallback via yt-dlp."
                )
                partial_dir = DOWNLOAD_DIR / "partials"
                partial_dir.mkdir(parents=True, exist_ok=True)
                partial_path = partial_dir / f"{username}_live_{timestamp}.direct-partial.mkv"
                suffix = 1
                while partial_path.exists():
                    partial_path = partial_dir / f"{username}_live_{timestamp}.direct-partial.{suffix}.mkv"
                    suffix += 1

                finalized_partial = finalize_recording(direct_raw_path, partial_path)
                if finalized_partial:
                    direct_candidate = finalized_partial
                    _remove_finalized_source(direct_raw_path, finalized_partial)
                else:
                    log.error(
                        "Trecho parcial do ffmpeg direto nao pode ser finalizado; bruto mantido: %s",
                        direct_raw_path,
                    )
                    primary_finalization_failed = True
        elif ok:
            log.warning("ffmpeg direto terminou sem erro, mas nao gerou arquivo bruto.")
        else:
            log.warning("ffmpeg direto falhou sem arquivo recuperavel; tentando fallback pelo perfil.")

    for source, url in urls:
        cmd = [*base_cmd, url]
        log.info("Tentando download via %s: %s", source, sanitize_sensitive_text(url))
        log.info("Comando: %s", sanitize_sensitive_text(" ".join(cmd)))

        try:
            ok = _run_ytdlp(
                cmd,
                debug_log_path,
                watch_dir=DOWNLOAD_DIR,
                watch_prefix=f"{username}_live_{timestamp}",
                progress_path=progress_path,
            )
        except Exception as exc:
            log.error("Erro inesperado no yt-dlp via %s: %s", source, exc)
            ok = False

        file_path = _find_download_result(username, timestamp)
        if file_path and file_path == final_path:
            size_mb = file_path.stat().st_size / (1024 * 1024)
            log.info("Download concluido diretamente: %s (%.1f MB)", file_path, size_mb)
            primary_candidate = file_path
            break

        raw_file = _find_raw_download_result(username, timestamp) or (file_path if file_path and file_path != final_path else None)
        if raw_file and raw_file.exists() and raw_file.stat().st_size > 0:
            raw_size_mb = raw_file.stat().st_size / (1024 * 1024)
            log.info("Processando arquivo bruto baixado via %s: %s (%.1f MB)", source, raw_file.name, raw_size_mb)
            finalized = finalize_recording(raw_file, final_path)
            if finalized:
                final_size_mb = finalized.stat().st_size / (1024 * 1024)
                log.info("Finalizacao e remux concluidos: %s (%.1f MB)", finalized, final_size_mb)
                _remove_finalized_source(raw_file, finalized)
                primary_candidate = finalized
                break

            log.error(
                "Finalizacao/remux falhou. Arquivo bruto mantido para reparo manual: %s",
                raw_file,
            )
            primary_finalization_failed = True
            break
        elif ok:
            log.warning("yt-dlp via %s terminou sem erro, mas nao gerou arquivo final nem bruto.", source)
        else:
            log.warning("yt-dlp via %s falhou sem arquivo recuperavel.", source)

    candidates = [candidate for candidate in (primary_candidate, direct_candidate) if candidate and candidate.exists()]
    if candidates:
        if len(candidates) == 1:
            promoted = _promote_recording(candidates[0], final_path)
            return str(promoted)

        best = choose_best_media_file(candidates)
        if best:
            promoted = _promote_recording(best, final_path)
            for candidate in candidates:
                if candidate != best and candidate != final_path and candidate.exists():
                    _move_to_alternates(candidate, "alternate")
            return str(promoted)

    if primary_finalization_failed:
        return None

    log.error("Nenhum arquivo final foi encontrado apos todas as tentativas de download.")
    _quarantine_invalid_artifacts(username, timestamp)
    return None
