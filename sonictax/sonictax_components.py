"""Shared SonicTax presentation, adapted from the supplied working prototype."""
from pathlib import Path
from typing import Callable, Optional

from nicegui import app, ui, Client

STATIC_DIR = Path(__file__).parent / 'sonictax_static'
CSS_PATH = STATIC_DIR / 'styles.css'
THEME_KEY = 'sonictax_dark'


def install_theme():
    """Install local fonts and shared styles for every page in this application."""
    _ensure_radiant_styles()


def _ensure_radiant_styles() -> None:
    # Register against NiceGUI's current app/head, including isolated test apps.
    # A module-level loaded flag would survive NiceGUI's reset between simulations.
    if not any(getattr(route, 'path', '') == '/static/{path:path}' for route in app.routes):
        app.add_static_files('/static', STATIC_DIR)
    if '<!-- sonictax-theme -->' not in Client.shared_head_html:
        ui.add_head_html('<!-- sonictax-theme -->', shared=True)
        ui.add_css(CSS_PATH, shared=True)
        ui.add_css(Path(__file__).with_name('sonictax_theme.css'), shared=True)


def radiant_button(
    text: str = '',
    *,
    icon: Optional[str] = None,
    on_click: Optional[Callable] = None,
) -> ui.button:
    """Create a styled radiant-orange NiceGUI button."""
    _ensure_radiant_styles()
    return ui.button(text, icon=icon, color=None, on_click=on_click).classes('radiant-orange-btn')


def theme_mode():
    """Restore presentation preference from the connected tab, never investor data."""
    install_theme()
    tab = app.storage.tab
    tab.setdefault(THEME_KEY, True)
    return ui.dark_mode(tab[THEME_KEY]).bind_value(tab, THEME_KEY)


def brand(dark, *, avatar=False):
    stem = 'avatar' if avatar else 'logo_head'
    return ui.image().bind_source_from(dark, 'value', backward=lambda value:
        f'/static/img/{stem}_{"dark" if value else "light"}.png').props(
            'fit=contain no-spinner alt="SonicTax"').classes('sonic-avatar' if avatar else 'sonic-logo')


def theme_controls(dark):
    with ui.row().classes('sonic-theme-controls').props('role=group aria-label="Colour theme"'):
        ui.label('Appearance').classes('pilot-caption')
        button('Dark', dark.enable).props('aria-label="Use dark theme"').mark('theme-dark').bind_enabled_from(
            dark, 'value', backward=lambda value: not value)
        button('Light', dark.disable).props('aria-label="Use light theme"').mark('theme-light').bind_enabled_from(
            dark, 'value')


def button(text, action=None, *, primary=False, disabled=False):
    """Compact routine action; deliberately separate from radiant navigation."""
    item = ui.button(text, color=None, on_click=action).props('no-caps unelevated').classes(
        'sonic-button' + (' sonic-action-primary' if primary else ''))
    if disabled:
        item.disable()
    return item


def sidebar_button(text, action=None, *, disabled=False):
    """Uniform, restrained section navigation; radiant actions remain separate."""
    return button(text, action, disabled=disabled).classes('sonic-sidebar-button')


def select_navigation(item, selected):
    item.classes(add='sonic-nav-selected' if selected else '',
                 remove='' if selected else 'sonic-nav-selected')
    item.props['aria-current'] = 'page' if selected else 'false'
