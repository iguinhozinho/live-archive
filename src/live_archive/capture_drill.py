from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import live_archive.downloader as downloader
from live_archive.config import DOWNLOAD_DIR, ensure_directories
from live_archive.media_finalizer import analyze_media_quality


class QuietStaticHandler(SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        if urlsplit(self.path).path.endswith("/manifest.mpd"):
            self.send_header("x-fb-video-broadcast-ended", "1")
        super().end_headers()

    def log_message(self, format: str, *args) -> None:
        return


def _check_binary(name: str) -> bool:
    if shutil.which(name):
        return True
    print(f"[FAIL] binario ausente no PATH: {name}")
    return False


def _check_ytdlp() -> bool:
    if shutil.which("yt-dlp"):
        return True
    result = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"], capture_output=True, text=True, timeout=15)
    if result.returncode == 0:
        return True
    print("[WARN] yt-dlp ausente; o fallback do downloader nao estara disponivel")
    return False


def _run_ffmpeg_dash(output_dir: Path, duration: int, size: str) -> Path | None:
    manifest = output_dir / "manifest.mpd"
    codec_attempts = [
        ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"],
        ["-c:v", "mpeg4", "-q:v", "5"],
    ]

    for video_codec_args in codec_attempts:
        cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={size}:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:sample_rate=44100",
            "-t",
            str(duration),
            *video_codec_args,
            "-g", "60",
            "-keyint_min", "60",
            "-sc_threshold", "0",
            "-force_key_frames", "expr:gte(t,n_forced*2)",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-f",
            "dash",
            "-seg_duration",
            "2",
            "-use_template",
            "1",
            "-use_timeline",
            "1",
            "manifest.mpd",
        ]

        result = subprocess.run(cmd, cwd=output_dir, capture_output=True, text=True, timeout=max(60, duration + 30))
        if result.returncode == 0 and manifest.exists():
            payload = manifest.read_text(encoding="utf-8")
            if 'type="static"' in payload:
                manifest.write_text(payload.replace('type="static"', 'type="dynamic"', 1), encoding="utf-8")
            print(f"[OK] MPD sintetico gerado com codec: {' '.join(video_codec_args)}")
            return manifest

        print(f"[WARN] ffmpeg falhou com codec {' '.join(video_codec_args)}: {(result.stderr or '').strip()[-800:]}")

    return None


def _start_http_server(directory: Path) -> tuple[ThreadingHTTPServer, str]:
    handler = lambda *args, **kwargs: QuietStaticHandler(*args, directory=str(directory), **kwargs)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, name="capture-drill-http", daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}/manifest.mpd"


def _verify_capture(filepath: Path, expected_duration: int, expected_size: str | None = None) -> bool:
    quality = analyze_media_quality(filepath)
    expected_dimensions = (
        tuple(int(part) for part in expected_size.lower().split("x", 1))
        if expected_size
        else None
    )
    payload = {
        "file": str(filepath),
        "valid": quality.validation.valid,
        "duration_seconds": quality.validation.duration,
        "size_bytes": quality.size_bytes,
        "bitrate_kbps": quality.bitrate_kbps,
        "video_gap_count": quality.video_gap_count,
        "video_max_gap_seconds": quality.video_max_gap_seconds,
        "audio_gap_count": quality.audio_gap_count,
        "audio_max_gap_seconds": quality.audio_max_gap_seconds,
        "video_resolution": [quality.validation.video_width, quality.validation.video_height],
        "issues": quality.validation.issues,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    duration = quality.validation.duration
    if not quality.validation.valid or duration is None or abs(duration - expected_duration) > 1:
        print(f"[FAIL] Gravacao invalida ou duracao fora do esperado ({expected_duration}s +/- 1s).")
        return False
    if quality.video_gap_count:
        print("[FAIL] A captura sintetica apresentou lacunas no video.")
        return False
    if quality.audio_gap_count:
        print("[FAIL] A captura sintetica apresentou lacunas no audio.")
        return False
    if expected_dimensions and (quality.validation.video_width, quality.validation.video_height) != expected_dimensions:
        print(
            "[FAIL] A resolucao final nao corresponde ao esperado "
            f"({expected_dimensions[0]}x{expected_dimensions[1]})."
        )
        return False

    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", str(filepath)],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[FAIL] Nao foi possivel verificar as trilhas: {type(exc).__name__}.")
        return False
    if probe.returncode or not {"audio", "video"}.issubset(probe.stdout.splitlines()):
        print("[FAIL] A gravacao sintetica precisa conter audio e video.")
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Teste local do pipeline de captura DASH.")
    parser.add_argument("--duration", type=int, default=12, help="Duracao do video sintetico em segundos.")
    parser.add_argument("--size", default="640x360", help="Resolucao do video sintetico, ex.: 640x360.")
    parser.add_argument("--keep-source", action="store_true", help="Mantem arquivos DASH sinteticos para inspecao.")
    parser.add_argument(
        "--keep-output",
        action="store_true",
        help="Mantem a gravacao final do drill. Por padrao ela fica em pasta temporaria e e apagada.",
    )
    args = parser.parse_args()

    ensure_directories()
    if not all(_check_binary(name) for name in ("ffmpeg", "ffprobe")):
        return 1
    ytdlp_available = _check_ytdlp()
    if not ytdlp_available:
        print("[WARN] Continuando com o teste do manifest local; o fallback via yt-dlp nao sera testado.")

    print("== Capture Drill ==")
    print(f"DOWNLOAD_DIR={DOWNLOAD_DIR}")
    print("Gerando uma mini-live DASH local e passando pelo downloader real...")

    temp_context = None if args.keep_source else tempfile.TemporaryDirectory(prefix="live_archive_capture_drill_")
    dash_dir = Path(tempfile.mkdtemp(prefix="live_archive_capture_drill_")) if args.keep_source else Path(temp_context.name)
    output_context = None if args.keep_output else tempfile.TemporaryDirectory(prefix="live_archive_capture_drill_output_")
    drill_download_dir = DOWNLOAD_DIR if args.keep_output else Path(output_context.name)
    try:
        manifest = _run_ffmpeg_dash(dash_dir, max(3, args.duration), args.size)
        if not manifest:
            print("[FAIL] nao foi possivel gerar MPD sintetico com ffmpeg")
            return 1

        server, manifest_url = _start_http_server(dash_dir)
        original_download_dir = downloader.DOWNLOAD_DIR
        # Older downloader revisions exposed this flag on the module. The
        # production downloader now owns the profile in config.py, so keep
        # the drill compatible without requiring a stale module attribute.
        original_dual_recording = getattr(downloader, "DUAL_RECORDING_ENABLED", None)
        original_downloader_args = downloader.YTDLP_DOWNLOADER_ARGS
        original_stall_timeout = downloader.YTDLP_STALL_TIMEOUT_SECONDS
        original_stall_check = downloader.YTDLP_STALL_CHECK_SECONDS
        try:
            print(f"[OK] Servidor DASH local: {manifest_url}")
            print(f"[OK] Saida do drill: {drill_download_dir}")
            # O drill usa MPD VOD curto; reconnect/gravacao dupla de live real podem reconectar no EOF para sempre.
            drill_download_dir.mkdir(parents=True, exist_ok=True)
            downloader.DOWNLOAD_DIR = drill_download_dir
            if original_dual_recording is not None:
                downloader.DUAL_RECORDING_ENABLED = False
            downloader.YTDLP_DOWNLOADER_ARGS = ""
            downloader.YTDLP_STALL_TIMEOUT_SECONDS = 20
            downloader.YTDLP_STALL_CHECK_SECONDS = 2
            result = downloader.download_live(
                "capture_drill",
                manifest_url=manifest_url,
                allow_profile_fallback=False,
            )
        finally:
            downloader.DOWNLOAD_DIR = original_download_dir
            if original_dual_recording is not None:
                downloader.DUAL_RECORDING_ENABLED = original_dual_recording
            downloader.YTDLP_DOWNLOADER_ARGS = original_downloader_args
            downloader.YTDLP_STALL_TIMEOUT_SECONDS = original_stall_timeout
            downloader.YTDLP_STALL_CHECK_SECONDS = original_stall_check
            server.shutdown()
            server.server_close()

        if not result:
            print("[FAIL] downloader nao produziu arquivo final")
            return 1

        final_path = Path(result)
        print(f"[OK] Arquivo final gerado: {final_path}")
        if not _verify_capture(final_path, args.duration, args.size):
            return 1
        if args.keep_output:
            print(f"[INFO] Gravacao do drill mantida em: {final_path}")
        print("[OK] Capture drill finalizado.")
        return 0
    finally:
        if args.keep_source:
            print(f"[INFO] Arquivos DASH sinteticos mantidos em: {dash_dir}")
        elif temp_context:
            temp_context.cleanup()
        if output_context:
            output_context.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
