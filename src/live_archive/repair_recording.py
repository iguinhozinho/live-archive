from __future__ import annotations

import argparse
from pathlib import Path

from live_archive.media_finalizer import finalize_recording, probe_media_file


def _print_validation(label: str, path: Path) -> None:
    validation = probe_media_file(path)
    status = "OK" if validation.valid else "SUSPEITO"
    duration = f"{validation.duration:.1f}s" if validation.duration else "N/A"
    print(f"{label}: {status} | duracao={duration} | arquivo={path}")
    if validation.issues:
        print("Problemas: " + "; ".join(validation.issues))
    if validation.stderr:
        print("ffprobe stderr: " + validation.stderr[-1000:])


def main() -> int:
    parser = argparse.ArgumentParser(description="Repara/remuxa gravacoes com timestamps ou duracao quebrados.")
    parser.add_argument("input", type=Path, help="Arquivo de gravacao a reparar.")
    parser.add_argument(
        "--output",
        type=Path,
        help="Caminho do arquivo reparado. Se omitido, cria .fixed.mkv ao lado do original.",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Substitui o arquivo original somente se o reparo passar na validacao.",
    )
    args = parser.parse_args()

    source = args.input.resolve()
    if args.output and args.replace:
        print("Erro: use --output ou --replace, nao os dois.")
        return 2

    _print_validation("Antes", source)
    repaired = finalize_recording(source, output=args.output, replace=args.replace)
    if not repaired:
        print("Reparo falhou. O arquivo original foi preservado.")
        return 1

    _print_validation("Depois", repaired)
    print(f"Arquivo reparado: {repaired}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
