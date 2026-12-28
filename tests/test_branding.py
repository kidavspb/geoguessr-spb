import json
import re
from pathlib import Path

import pytest


def _assert_manifest_icons_exist(app, manifest_name, variant):
    static_dir = Path(app.static_folder)
    manifest = json.loads((static_dir / manifest_name).read_text())
    assert {icon['src'] for icon in manifest['icons']} == {
        f'/static/favicons/{variant}/icon-{size}.png' for size in (192, 512)
    }
    for icon in manifest['icons']:
        assert (static_dir / icon['src'].removeprefix('/static/')).is_file()


def test_production_branding_uses_production_assets(client, app, monkeypatch):
    monkeypatch.setitem(app.config, 'FAVICON_VARIANT', 'prod')

    page = client.get('/').get_data(as_text=True)

    assert '/static/manifest.json?v=' in page
    assert '/static/favicons/prod/favicon.svg?v=' in page
    assert '/static/favicons/dev/' not in page
    assert client.get('/favicon.ico').data == (
        Path(app.static_folder) / 'favicons/prod/favicon.ico'
    ).read_bytes()
    _assert_manifest_icons_exist(app, 'manifest.json', 'prod')


def test_dev_branding_uses_separate_assets(client, app, monkeypatch):
    monkeypatch.setitem(app.config, 'FAVICON_VARIANT', 'dev')

    page = client.get('/').get_data(as_text=True)
    admin_page = client.get('/admin').get_data(as_text=True)

    manifest_link = re.search(r'<link rel="manifest"[^>]*>', page).group()
    assert '/static/manifest-dev.json?v=' in manifest_link
    assert 'crossorigin="use-credentials"' in manifest_link
    assert '/static/favicons/dev/favicon.svg?v=' in page
    assert '/static/favicons/dev/favicon.svg?v=' in admin_page
    assert client.get('/favicon.ico').data == (
        Path(app.static_folder) / 'favicons/dev/favicon.ico'
    ).read_bytes()
    _assert_manifest_icons_exist(app, 'manifest-dev.json', 'dev')


@pytest.mark.parametrize('variant', ['dev', 'prod'])
def test_apple_touch_icon_fallbacks_match_page(client, app, monkeypatch, variant):
    monkeypatch.setitem(app.config, 'FAVICON_VARIANT', variant)
    page = client.get('/').get_data(as_text=True)
    link = re.search(r'<link rel="apple-touch-icon"[^>]*>', page).group()
    assert 'sizes="180x180"' in link
    assert f'/static/favicons/{variant}/apple-touch-icon.png?v=' in link
    icon = (Path(app.static_folder) / 'favicons' / variant / 'apple-touch-icon.png').read_bytes()
    for suffix in ('', '-precomposed', '-240x240', '-240x240-precomposed'):
        response = client.get(f'/apple-touch-icon{suffix}.png')
        assert response.status_code == 200
        assert response.mimetype == 'image/png'
        assert response.data == icon


def test_index_revalidates_html_and_templates_auto_reload(client, app):
    response = client.get('/')

    assert app.config['TEMPLATES_AUTO_RELOAD'] is True
    assert app.jinja_env.auto_reload is True
    assert response.headers['Cache-Control'] == 'no-cache, max-age=0, must-revalidate'


def test_optional_font_and_logo_use_versioned_urls(client, app, monkeypatch, tmp_path):
    page = client.get('/').get_data(as_text=True)
    logos = re.findall(r'/static/img/logo-mark\.svg\?v=\d+', page)
    assert logos and len(set(logos)) == 1
    assert client.get(logos[0]).cache_control.immutable

    monkeypatch.setattr(app, 'static_folder', str(tmp_path))
    assert 'ALS_SPb.woff2' not in client.get('/').get_data(as_text=True)
    font = tmp_path / 'fonts' / 'ALS_SPb.woff2'
    font.parent.mkdir()
    font.write_bytes(b'local font fixture')
    url = f'/static/fonts/ALS_SPb.woff2?v={font.stat().st_mtime_ns}'
    assert url in client.get('/').get_data(as_text=True)
    assert client.get(url).cache_control.immutable
