"""Disposable CPU-only worker for the optional, locally installed pix2tex model."""

import os
import sys
from contextlib import redirect_stdout
from types import SimpleNamespace


def _offline(event, args):
    if event.startswith('socket.') or event in {'subprocess.Popen', 'os.system', 'os.startfile', 'os.startfile/2'}:
        raise PermissionError('Equation OCR is offline.')


def main():
    from services.ocr import MAX_IMAGE_BYTES, _local_file, decode
    from services.source_guard import install

    checkpoint = _local_file(sys.argv[1])
    if checkpoint is None:
        raise FileNotFoundError('Install the local pix2tex checkpoint first.')
    install()
    sys.addaudithook(_offline)
    os.environ.update(NO_ALBUMENTATIONS_UPDATE='1', HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1',
                      TORCH_FORCE_WEIGHTS_ONLY_LOAD='1', OMP_NUM_THREADS='2')
    with redirect_stdout(sys.stderr):
        from pix2tex import cli

        def no_download(*_args, **_kwargs):
            raise FileNotFoundError('Install the local pix2tex checkpoint first.')

        cli.download_checkpoints = no_download
        cli.clipboard.copy = lambda _text: None
        model = cli.LatexOCR(SimpleNamespace(config='settings/config.yaml', checkpoint=str(checkpoint),
                                              no_cuda=True, no_resize=True))
        result = model(decode(sys.stdin.buffer.read(MAX_IMAGE_BYTES + 1)))
    sys.stdout.buffer.write(result.encode('utf-8'))


if __name__ == '__main__':
    main()
