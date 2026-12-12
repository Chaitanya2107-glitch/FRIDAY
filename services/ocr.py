"""Offline OCR. Recognition returns a draft and cannot run a solver."""

import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
from collections import defaultdict
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from services.computation.engine import MAX_INPUT

MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 24_000_000
MIN_CONFIDENCE = 80
_FORMATS = {'PNG', 'JPEG', 'WEBP'}
_slots = threading.BoundedSemaphore(2)
_flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0

WINDOWS_INSTALL = (
    'OpenCV: Run venv\\Scripts\\python.exe -m pip install opencv-python-headless\n'
    'Tesseract: Install Tesseract from the UB Mannheim Windows installer with English data. '
    'Add its folder to PATH or set TESSERACT_EXE to its full local path. Run tesseract --version and '
    'tesseract --list-langs to check for eng.\n'
    'Optional equation OCR: Run venv\\Scripts\\python.exe -m pip install pix2tex==0.1.4. '
    'Download weights.pth from the official LaTeX-OCR v0.0.1 release, then set PIX2TEX_CHECKPOINT '
    'to its full local path. See docs/SCIENCE_UPGRADE.md.'
)
HANDWRITING = 'Handwriting is unreliable. For best results, use clear printed text.'


class OcrError(ValueError):
    pass


@dataclass(frozen=True)
class Draft:
    text: str
    confidence: float

    @property
    def needs_typing(self):
        return not self.text.strip() or len(self.text) > MAX_INPUT or self.confidence < MIN_CONFIDENCE


def confirmation_text(draft, *, confirmed=False, text=None):
    if confirmed is not True:
        raise OcrError('Confirm the text before solving.')
    if text is None:
        if draft.needs_typing:
            raise OcrError('The reading is uncertain. Retake the capture or type the problem.')
        text = draft.text
    if (not isinstance(text, str) or not text.strip() or len(text.strip()) > MAX_INPUT
            or any(ord(ch) < 32 and ch not in '\n\r\t' for ch in text)):
        raise OcrError(f'Type a problem of 1 to {MAX_INPUT} characters.')
    return text.strip()


def confirm(draft, *, confirmed=False, text=None):
    """Check explicit consent, then send only the text the person approved to M1."""
    source = confirmation_text(draft, confirmed=confirmed, text=text)
    from services.science import compute

    return compute(source)


def decode(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_IMAGE_BYTES:
        raise OcrError('Use a JPEG, PNG or WebP photo under 16 MB.')
    try:
        with Image.open(BytesIO(data), formats=tuple(_FORMATS)) as source:
            if source.width * source.height > MAX_PIXELS or getattr(source, 'n_frames', 1) != 1:
                raise OcrError('Use a single image under 24 megapixels.')
            return ImageOps.exif_transpose(source).convert('RGB')
    except (Image.DecompressionBombError, OSError, SyntaxError) as error:
        raise OcrError('Could not read this photo. Choose a JPEG, PNG or WebP image.') from error


def preprocess(source):
    try:
        import cv2
        import numpy as np
    except (ImportError, OSError) as error:
        raise OcrError('OpenCV is unavailable.\n' + WINDOWS_INSTALL) from error
    if not 0 < source.width * source.height <= MAX_PIXELS:
        raise OcrError('Capture a smaller region, up to 24 megapixels.')
    gray = cv2.cvtColor(np.asarray(source.convert('RGB')), cv2.COLOR_RGB2GRAY)
    if max(gray.shape) > 2400:
        scale = 2400 / max(gray.shape)
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    _, cleaned = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    if np.median(np.concatenate((cleaned[0], cleaned[-1], cleaned[:, 0], cleaned[:, -1]))) < 128:
        cleaned = cv2.bitwise_not(cleaned)
        gray = cv2.bitwise_not(gray)
    points = cv2.findNonZero(cv2.bitwise_not(cleaned))
    if points is None or len(points) < 10:
        raise OcrError('I found no printed text. Retake the capture or type the problem.')
    angle = (cv2.minAreaRect(points)[2] + 45) % 90 - 45
    if .3 <= abs(angle) <= 15:
        height, width = cleaned.shape
        matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1)
        gray = cv2.warpAffine(gray, matrix, (width, height), flags=cv2.INTER_CUBIC, borderValue=255)
        _, cleaned = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    x, y, width, height = cv2.boundingRect(cv2.bitwise_not(cleaned))
    cropped = cleaned[y:y + height, x:x + width]
    if height < 42:
        cropped = cv2.resize(cropped, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    padded = cv2.copyMakeBorder(cropped, 18, 18, 18, 18, cv2.BORDER_CONSTANT, value=255)
    return Image.fromarray(padded), Image.fromarray(gray)


def _local_file(value):
    if not value:
        return None
    from plugins.smart_clipboard.windows import local_path

    path = local_path(str(Path(value).expanduser()))
    return path if path and path.is_file() else None


def _tesseract():
    configured = os.environ.get('TESSERACT_EXE')
    program_files = Path(os.environ.get('ProgramFiles', 'C:/Program Files'))
    executable = _local_file(configured or shutil.which('tesseract'))
    return executable or (None if configured else _local_file(program_files / 'Tesseract-OCR' / 'tesseract.exe'))


def _pix_checkpoint():
    checkpoint = _local_file(os.environ.get('PIX2TEX_CHECKPOINT'))
    if checkpoint is None:
        raise OcrError('Optional pix2tex weights are missing.\n' + WINDOWS_INSTALL)
    return checkpoint


def parse_tsv(value):
    lines, confidence = defaultdict(list), []
    for entry in value.splitlines()[1:]:
        fields = entry.split('\t', 11)
        if len(fields) != 12 or fields[0] != '5' or not (word := fields[11].strip()):
            continue
        try:
            start, width, score = int(fields[6]), int(fields[8]), float(fields[10])
        except ValueError:
            continue
        if not 0 <= score <= 100 or width <= 0:
            continue
        lines[tuple(fields[1:5])].append((start, width, word))
        confidence.append(score)
    if not confidence:
        return Draft('', 0)
    output = []
    for words in lines.values():
        gap = statistics.median(width / len(word) for _, width, word in words) * 1.9
        start, width, line = words[0]
        for left, length, word in words[1:]:
            line += ('\t' if left - start - width > gap else ' ') + word
            start, width = left, length
        output.append(line)
    return Draft('\n'.join(output), min(confidence))


def _equation(latex):
    text = re.sub(r'\\(?:left|right)(?![a-z])', '', latex)
    text = re.sub(r'\\(?:cdot|times)(?![a-z])', '*', text)
    text = re.sub(r'\\frac\{([^{}]+)\}\{([^{}]+)\}', r'(\1)/(\2)', text)
    return re.sub(r'\^\{([^{}]+)\}', r'^(\1)', text).strip('$ \t\r\n')


def _run(command, image, seconds):
    stream = BytesIO()
    image.save(stream, 'PNG')
    return subprocess.run(command, input=stream.getvalue(), capture_output=True, check=False,
                          timeout=seconds, creationflags=_flags)


def recognize(source, *, equations=False):
    if not _slots.acquire(blocking=False):
        raise OcrError('Another local scan is running. Try again shortly.')
    try:
        if equations:
            command = [sys.executable, '-B', '-m', 'services.ocr_pix2tex', str(_pix_checkpoint())]
        elif executable := _tesseract():
            command = [str(executable), 'stdin', 'stdout', '-l', 'eng', '--psm', '6', 'tsv']
        else:
            raise OcrError('Tesseract is unavailable.\n' + WINDOWS_INSTALL)
        image, grayscale = preprocess(source)
        try:
            process = _run(command, image, 25 if equations else 8)
        except subprocess.TimeoutExpired as error:
            raise OcrError('Local OCR timed out. Try a smaller region or type the problem.') from error
        except OSError as error:
            raise OcrError('Could not start local OCR.\n' + WINDOWS_INSTALL) from error
        if process.returncode:
            component = 'pix2tex or its local checkpoint' if equations else 'Tesseract or its English language data'
            raise OcrError(component + ' is unavailable.\n' + WINDOWS_INSTALL)
        output = process.stdout.decode('utf-8', 'replace')[:100_000]
        # pix2tex exposes no confidence score. It always needs a manually typed confirmation.
        if equations:
            return Draft(_equation(output)[:MAX_INPUT + 1], 0)
        draft = parse_tsv(output)
        if draft.confidence < MIN_CONFIDENCE:
            retry = grayscale
            if image.width >= 3 * image.height:
                command[-2] = '13'
                retry = image
            try:
                fallback = _run(command, retry, 4)
                if fallback.returncode == 0:
                    other = parse_tsv(fallback.stdout.decode('utf-8', 'replace')[:100_000])
                    if other.confidence >= MIN_CONFIDENCE or not draft.text:
                        return other
            except (OSError, subprocess.TimeoutExpired):
                pass
        return draft
    finally:
        _slots.release()
