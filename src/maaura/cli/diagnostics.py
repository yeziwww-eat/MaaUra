import argparse
import io
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from maaura.core.paths import runtime_paths
from maaura.runtime.diag_bundle import build_diagnostics_zip


def main(argv=None):
    parser = argparse.ArgumentParser(description='导出脱敏诊断包')
    parser.add_argument('action', choices=['export'])
    parser.add_argument('--output', type=Path)
    parser.add_argument('--runtime-root', type=Path)
    args = parser.parse_args(argv)
    data, filename = build_diagnostics_zip(runtime_root=args.runtime_root)
    output = args.output or runtime_paths(args.runtime_root).tmp / filename
    output.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=output.parent, delete=False)
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, output)
    finally:
        Path(stream.name).unlink(missing_ok=True)
    with ZipFile(io.BytesIO(data)) as archive:
        print(f'{output} ({len(data)} bytes)')
        print(*archive.namelist(), sep='\n')


if __name__ == '__main__':
    main()
