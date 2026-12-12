import asyncio
import re
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from services import ocr, science

SAMPLES = (
    ('equation', '2x + 6 = 14', 0), ('equation', '5x - 7 = 18', 0),
    ('equation', '3y + 9 = 24', 0), ('equation', '7a - 3 = 32', 0),
    ('equation', 'x^2 - 5x + 6 = 0', 0), ('equation', '(x + 4)/2 = 7', 0),
    ('table', 'time    length\n0       10.2\n2       14.5\n4       19.0', 0),
    ('table', 'mass    force\n10      28.0\n20      56.0\n30      84.0', 0),
    ('table', 'volts   amps\n1.5     0.20\n3.0     0.40\n4.5     0.60', 0),
    ('tilted photo', '6x + 12 = 36', 5), ('tilted photo', '4y - 8 = 20', -4),
    ('tilted photo', 'time    height\n2       16.4\n3       17.6\n4       18.3', 4),
)


def photo(text, tilt, *, sans=False):
    font = next((path for path in (Path('C:/Windows/Fonts/arial.ttf' if sans else 'C:/Windows/Fonts/consola.ttf'),
                                   Path('/usr/share/fonts/truetype/dejavu') / ('DejaVuSans.ttf' if sans else 'DejaVuSansMono.ttf'))
                 if path.is_file()), None)
    font = ImageFont.truetype(str(font), 44) if font else ImageFont.load_default(size=40)
    source = Image.new('RGB', (680, 320), '#faf9f4')
    draw = ImageDraw.Draw(source)
    if tilt:
        for x in range(source.width):
            base = 232 + x * 20 // source.width
            draw.line((x, 0, x, source.height), fill=(base, base - 1, base - 5))
    draw.multiline_text((48, 58), text, font=font, fill='#151519', spacing=12)
    image = source.rotate(tilt, resample=Image.Resampling.BICUBIC, fillcolor='#f3f1eb') if tilt else source
    output = BytesIO()
    image.save(output, 'JPEG' if tilt else 'PNG', quality=87)
    return output.getvalue()


def normalized(value):
    return '\n'.join(re.sub(r'\s+', ' ', line).strip() for line in value.strip().splitlines())


def test_ocr_samples_measure_accuracy():
    if not ocr._tesseract():
        pytest.skip('Install Tesseract with English data for OCR accuracy measurements.')
    pytest.importorskip('cv2')
    categories = {}
    for index, (kind, expected, tilt) in enumerate(SAMPLES):
        draft = ocr.recognize(ocr.decode(photo(expected, tilt, sans=kind != 'table' and index % 2 == 1)))
        exact, observed = normalized(expected), normalized(draft.text)
        if '=' in expected:
            exact, observed = re.sub(r'\s+', '', exact), re.sub(r'\s+', '', observed)
        score = SequenceMatcher(None, exact, observed, autojunk=False).ratio()
        categories.setdefault(kind, []).append((exact == observed, score))
        print(f'{kind:12} exact={exact == observed} match={score:.1%} confidence={draft.confidence:.1f}')
    for kind, scores in categories.items():
        print(f'{kind:12} {sum(exact for exact, _ in scores)}/{len(scores)} exact; '
              f'{sum(score for _, score in scores) / len(scores):.1%} character similarity')
        assert sum(score for _, score in scores) / len(scores) >= .85
    assert sum(exact for scores in categories.values() for exact, _ in scores) >= 5


def test_confirmation_is_required_independent_of_confidence(monkeypatch):
    calls = []
    monkeypatch.setattr(science, 'compute', calls.append)
    good = ocr.Draft('2x=4', 99)
    uncertain = ocr.Draft('2x=9', 22)
    for draft in (good, uncertain):
        with pytest.raises(ocr.OcrError, match='Confirm'):
            ocr.confirm(draft, text='2x=4')
        with pytest.raises(ocr.OcrError, match='Confirm'):
            ocr.confirm(draft, confirmed=1)
    with pytest.raises(ocr.OcrError, match='Retake'):
        ocr.confirm(uncertain, confirmed=True)
    assert calls == []
    ocr.confirm(good, confirmed=True)
    ocr.confirm(uncertain, confirmed=True, text=' 2x=6 ')
    assert calls == ['2x=4', '2x=6']


def test_missing_ocr_dependencies_and_unsupported_image(monkeypatch):
    monkeypatch.setattr(ocr, '_tesseract', lambda: None)
    monkeypatch.delenv('PIX2TEX_CHECKPOINT', raising=False)
    with pytest.raises(ocr.OcrError, match='UB Mannheim'):
        ocr.recognize(Image.new('RGB', (100, 100)))
    with pytest.raises(ocr.OcrError, match='weights.pth'):
        ocr.recognize(Image.new('RGB', (100, 100)), equations=True)
    with pytest.raises(ocr.OcrError, match='Could not read'):
        ocr.decode(b'not an image')


def test_screen_command_opens_review_without_model(monkeypatch):
    from types import SimpleNamespace

    from services import ocr_commands, plugin_runtime

    opened = []
    monkeypatch.setattr(plugin_runtime, 'current_manager', lambda: SimpleNamespace(
        get_service=lambda key: SimpleNamespace(open_ocr=lambda: opened.append(key) or 'Review first.')))
    result = asyncio.run(ocr_commands.try_command('Solve what is on my screen!', remote=True))
    assert not result.success and not opened
    result = asyncio.run(ocr_commands.try_command('Solve what is on my screen!'))
    assert result.success and opened == ['study']
