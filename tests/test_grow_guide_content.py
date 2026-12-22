"""Static regression for the full, bilingual, read-only Grow-Guide."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / 'api' / 'static'


def test_complete_bilingual_reference():
    for lang in ('de', 'en'):
        source = (ROOT / 'docs' / f'grow-guide-{lang}.md').read_text(encoding='utf-8')
        rendered = (STATIC / f'grow-guide-{lang}.html').read_text(encoding='utf-8')
        headings = re.findall(r'^## (.+)$', source, re.M)
        assert len(headings) == 20
        assert len(re.findall(r'class="guide-section"', rendered)) == 20
        assert len(re.findall(r'<table>', rendered)) >= 5
        assert len(re.findall(r'<a target="_blank" rel="noopener noreferrer"', rendered)) == 15
        assert all(f'id="guide-{lang}-{i}"' in rendered for i in range(1, 21))
    assert 'Blüte Woche 5–7' in (ROOT / 'docs' / 'grow-guide-de.md').read_text(encoding='utf-8')
    assert 'Flowering weeks 5–7' in (ROOT / 'docs' / 'grow-guide-en.md').read_text(encoding='utf-8')


def test_template_retains_framework_without_any_esp_writes():
    html = (STATIC / 'grow-guide-page.html').read_text(encoding='utf-8')
    source = (ROOT / 'api' / 'app.py').read_text(encoding='utf-8')
    assert 'def grow_guide_page(request: Request):' in source
    assert 'url="/app?page=grow-guide"' in source
    assert 'guide_assets / "grow-guide-de.html"' in source
    assert 'guide_assets / "grow-guide-en.html"' in source
    assert 'gt_lang' in html and 'gt_theme' in html
    assert 'guideLangToggle' in html and 'guideSearch' in html
    assert 'fetch(' not in html and 'POST' not in html and 'PATCH' not in html
    assert 'Die Angaben sind Orientierungswerte' in html


def test_autoflower_cuttings_age_note_is_localized_and_rendered():
    phrases = {
        'de': 'Nicht sinnvoll: Stecklinge behalten das Alter der Mutterpflanze.',
        'en': 'Not practical: cuttings retain the mother plant’s age.',
    }
    for lang, phrase in phrases.items():
        source = (ROOT / 'docs' / f'grow-guide-{lang}.md').read_text(encoding='utf-8')
        rendered = (STATIC / f'grow-guide-{lang}.html').read_text(encoding='utf-8')
        assert phrase in source
        assert phrase in rendered


def test_stage_ph_ec_and_temperature_metadata():
    for lang in ('de', 'en'):
        source = (ROOT / 'docs' / f'grow-guide-{lang}.md').read_text(encoding='utf-8')
        rendered = (STATIC / f'grow-guide-{lang}.html').read_text(encoding='utf-8')
        assert '### 14.4' in source
        assert 'data-temp-c="1:3" data-temp-kind="delta"' in rendered
        assert 'data-temp-c="22:25" data-temp-kind="absolute"' in rendered
        assert len(re.findall(r'data-temp-kind="delta"', rendered)) == 1
        assert rendered.count('°C') == rendered.count('data-temp-c=')
        for chapter in range(4, 13):
            section = rendered.split(f'id="guide-{lang}-{chapter}"', 1)[1].split('</section>', 1)[0]
            assert 'pH / EC' in section
        assert 'mS/cm' in rendered
