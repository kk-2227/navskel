from navskel.ui import scale as scale_module

DARK_PALETTE = {
    "sidebar_bg": "#1e2128",
    "search_bg": "#16181e",
    "search_border": "#3a3d44",
    "search_placeholder": "#5e636c",
    "search_text": "#c9ccd3",
    "caption": "#777d87",
    "count": "#686c72",
    "name": "#95989f",
    "name_selected": "#8ea4bb",
    "selection": "#304b68",
    "window_bg": "#24272e",
    "toolbar_bg": "#20232a",
    "tab_bg": "#2b3036",
    "tab_active_bg": "#2f3541",
    "panel_bg": "#252932",
    "field_bg": "#14191f",
    "table_header_bg": "#29303a",
    "table_bg": "#1c2029",
    "status_bg": "#20242d",
    "transfer_bg": "#232a34",
    "footer_bg": "#181b22",
    "separator": "#32363f",
    "row_bg": "#21252e",
    "button_bg": "#30343d",
    "button_border": "#3c4049",
    "button_hover_bg": "#3a3e47",
    "button_active_bg": "#2a2e37",
    "button_disabled_bg": "#2b2f38",
    "button_disabled_border": "#32363f",
    "button_text": "#ccd0d9",
    "button_disabled_text": "#8a8e97",
    "flat_hover_bg": "#30343d",
    "flat_active_bg": "#2a2e37",
    "header_button_text": "#b2bac5",
    "primary_bg": "#3273b5",
    "primary_hover_bg": "#3b7cc0",
    "primary_active_bg": "#2a639e",
    "primary_text": "#ffffff",
    "row_text": "#d0d4dd",
    "row_selected_text": "#c9dff7",
    "mode_text": "#a8adb8",
    "table_header_text": "#b8beca",
}

LIGHT_PALETTE = {
    "sidebar_bg": "@theme_bg_color",
    "search_bg": "@theme_base_color",
    "search_border": "@borders",
    "search_placeholder": "alpha(@theme_fg_color, 0.55)",
    "search_text": "@theme_text_color",
    "caption": "alpha(@theme_fg_color, 0.62)",
    "count": "alpha(@theme_fg_color, 0.58)",
    "name": "@theme_fg_color",
    "name_selected": "@theme_selected_fg_color",
    "selection": "@theme_selected_bg_color",
    "window_bg": "@theme_bg_color",
    "toolbar_bg": "@theme_bg_color",
    "tab_bg": "@theme_bg_color",
    "tab_active_bg": "@theme_base_color",
    "panel_bg": "@theme_bg_color",
    "field_bg": "@theme_base_color",
    "table_header_bg": "@theme_bg_color",
    "table_bg": "@theme_base_color",
    "status_bg": "@theme_bg_color",
    "transfer_bg": "@theme_bg_color",
    "footer_bg": "@theme_bg_color",
    "separator": "@borders",
    "row_bg": "@theme_bg_color",
    "button_bg": "@theme_base_color",
    "button_border": "@borders",
    "button_hover_bg": "alpha(@theme_fg_color, 0.10)",
    "button_active_bg": "alpha(@theme_fg_color, 0.18)",
    "button_disabled_bg": "@theme_bg_color",
    "button_disabled_border": "@borders",
    "button_text": "@theme_text_color",
    "button_disabled_text": "alpha(@theme_fg_color, 0.45)",
    "flat_hover_bg": "alpha(@theme_fg_color, 0.08)",
    "flat_active_bg": "alpha(@theme_fg_color, 0.16)",
    "header_button_text": "alpha(@theme_fg_color, 0.75)",
    "primary_bg": "@theme_selected_bg_color",
    "primary_hover_bg": "@theme_selected_bg_color",
    "primary_active_bg": "@theme_selected_bg_color",
    "primary_text": "@theme_selected_fg_color",
    "row_text": "@theme_fg_color",
    "row_selected_text": "@theme_selected_fg_color",
    "mode_text": "alpha(@theme_fg_color, 0.62)",
    "table_header_text": "alpha(@theme_fg_color, 0.70)",
}

_MAX_DEPTH_CLASS = 5


def palette(dark: bool) -> dict:
    return DARK_PALETTE if dark else LIGHT_PALETTE


def build_css(dark: bool, scale_percent: int | None = None,
              terminal_theme: str | None = None) -> str:
    colors = palette(dark)
    if scale_percent is None:
        scale_percent = scale_module.current_scale()
    px = lambda value: scale_module.px(value) if False else max(1, int(round(
        float(value) * scale_percent / 100.0)))
    rows = []
    rows.append(f"#catalog-panel {{ background-color: {colors['sidebar_bg']}; }}")
    rows.append(
        f"#catalog-tree-scrolled {{ background-color: {colors['sidebar_bg']}; }}")
    rows.append(f"#catalog-tree {{ background-color: {colors['sidebar_bg']}; }}")
    rows.append(
        "#catalog-search {\n"
        f"  min-height: {px(27)}px;\n"
        f"  margin-left: {px(11)}px;\n"
        f"  margin-right: {px(12)}px;\n"
        f"  border-radius: {px(4)}px;\n"
        f"  border: 1px solid {colors['search_border']};\n"
        f"  background-color: {colors['search_bg']};\n"
        f"  color: {colors['search_placeholder']};\n"
        f"  padding-left: {px(11)}px;\n"
        f"  padding-right: {px(11)}px;\n"
        "}")
    rows.append(
        "#catalog-search > text {\n"
        f"  background-color: {colors['search_bg']};\n"
        f"  color: {colors['search_text']};\n"
        "}")
    rows.append(
        "#catalog-caption-row {\n"
        f"  margin-left: {px(15)}px;\n"
        f"  margin-right: {px(25)}px;\n"
        "}")
    rows.append(
        "#catalog-caption {\n"
        f"  font-size: {px(11)}px;\n"
        "  letter-spacing: 1px;\n"
        f"  color: {colors['caption']};\n"
        "}")
    rows.append(
        "#catalog-caption-count {\n"
        f"  font-size: {px(11)}px;\n"
        f"  color: {colors['count']};\n"
        "}")
    rows.append(
        "#catalog-tree > row {\n"
        f"  padding-left: {px(3)}px;\n"
        f"  padding-right: {px(5)}px;\n"
        f"  margin-left: {px(5)}px;\n"
        f"  margin-right: {px(5)}px;\n"
        f"  border-radius: {px(5)}px;\n"
        "}")
    rows.append(
        "#catalog-tree > row:selected {\n"
        f"  background-color: {colors['selection']};\n"
        "}")
    rows.append(f"#catalog-row-box {{ min-height: {px(25)}px; }}")
    rows.append(
        "#catalog-row-box.catalog-row-top {\n"
        f"  padding-top: {px(3)}px;\n"
        "}")
    rows.append(
        "#catalog-row-box.catalog-row-leaf {\n"
        f"  padding-left: {px(4)}px;\n"
        "}")
    rows.append(
        "#catalog-name {\n"
        f"  font-size: {px(12)}px;\n"
        f"  margin-left: {px(7)}px;\n"
        f"  color: {colors['name']};\n"
        "}")
    rows.append(
        "#catalog-tree > row:selected #catalog-name {\n"
        f"  color: {colors['name_selected']};\n"
        "}")
    rows.append(
        "#catalog-count {\n"
        f"  font-size: {px(11)}px;\n"
        f"  margin-right: {px(15)}px;\n"
        f"  color: {colors['count']};\n"
        "}")
    rows.append(
        "#sftp-transfer-strip-progress {\n"
        f"  min-height: {px(8)}px;\n"
        "}")
    rows.append(
        "#sftp-transfer-strip-progress trough {\n"
        f"  min-height: {px(8)}px;\n"
        f"  border-radius: {px(4)}px;\n"
        "  background: alpha(currentColor, 0.15);\n"
        "}")
    rows.append(
        "#sftp-transfer-strip-progress progress {\n"
        f"  min-height: {px(8)}px;\n"
        f"  border-radius: {px(4)}px;\n"
        "}")
    rows.append(
        "#sftp-file-table, #sftp-upload, #sftp-download, #sftp-mkdir,\n"
        "#sftp-transfer-file, #sftp-transfer-stats, #sftp-transfer-arrow {\n"
        f"  font-size: {px(13)}px;\n"
        "}")
    rows.append(
        "#sftp-status-line, #sftp-transfer-cancel, #sftp-transfer-counter {\n"
        f"  font-size: {px(12)}px;\n"
        "}")
    rows.append(f".sessions-notebook tab {{ font-size: {px(13)}px; }}")
    if terminal_theme == "dark" and not dark:
        rows.append(
            ".ssh-terminal-page.terminal-dark {\n"
            f"  background-color: {DARK_PALETTE['window_bg']};\n"
            f"  color: {DARK_PALETTE['primary_text']};\n"
            "}")
    elif terminal_theme not in (None, "dark", "follow"):
        raise ValueError("invalid terminal theme")
    rows.append(
        ".terminal-pane-header {\n"
        f"  font-size: {px(12)}px;\n"
        f"  padding: 0 {px(4)}px;\n"
        "}")
    rows.append(".terminal-pane.split { border: 2px solid transparent; }")
    rows.append(
        f".terminal-pane.split.active {{ border-color: {colors['primary_bg']}; }}")
    rows.append(
        ".terminal-pane-state { "
        f"min-width: {px(20)}px; min-height: {px(16)}px; }}")
    rows.append(
        ".terminal-pane-state > box {\n"
        f"  min-width: {px(8)}px;\n"
        f"  min-height: {px(8)}px;\n"
        "  border-radius: 50%;\n"
        "}")
    for state, color in (("running", "#2ea043"), ("busy", "#d29922"),
                         ("stopped", "#e5484d")):
        rows.append(
            f".terminal-pane-state.{state} > box {{ background-color: {color}; }}")
    rows.append(
        ".terminal-search {\n"
        f"  font-size: {px(13)}px;\n"
        f"  padding: {px(2)}px {px(4)}px;\n"
        "}")
    rows.append(
        ".terminal-search button {\n"
        f"  min-height: {px(24)}px;\n"
        f"  min-width: {px(24)}px;\n"
        "  padding: 0;\n"
        "}")
    rows.append(
        ".terminal-search entry { min-height: "
        f"{px(24)}px; }}")
    rows.append(
        ".terminal-pane-header button {\n"
        "  background: none;\n"
        "  border: none;\n"
        "  box-shadow: none;\n"
        "  color: inherit;\n"
        f"  min-height: {px(16)}px;\n"
        f"  min-width: {px(24)}px;\n"
        f"  padding: 0 {px(4)}px;\n"
        "}")
    rows.append(
        ".terminal-pane-header button:hover {\n"
        "  background: alpha(currentColor, 0.15);\n"
        "}")
    rows.append(
        ".terminal-pane-header.active {\n"
        f"  background-color: alpha({colors['primary_bg']}, 0.35);\n"
        "}")
    rows.append(".terminal-pane-header.active label { font-weight: bold; }")
    rows.append(
        ".terminal-split > separator {\n"
        f"  background-color: {colors['separator']};\n"
        "}")
    rows.append(f"#app-window {{ background-color: {colors['window_bg']}; }}")
    rows.append(f"#app-root {{ background-color: {colors['window_bg']}; }}")
    rows.append(f"#app-toolbar {{ background-color: {colors['toolbar_bg']}; }}")
    rows.append(
        "#sessions-stack {\n"
        f"  background-color: {colors['window_bg']};\n"
        "}")
    rows.append(
        "#sessions-notebook > header {\n"
        f"  background-color: {colors['tab_bg']};\n"
        "}")
    rows.append(
        "#sessions-notebook > header tab {\n"
        f"  background-color: {colors['tab_bg']};\n"
        "}")
    rows.append(
        "#sessions-notebook > header tab:checked {\n"
        f"  background-color: {colors['tab_active_bg']};\n"
        "}")
    rows.append(f"#sftp-panel-root {{ background-color: {colors['panel_bg']}; }}")
    rows.append(
        "#sftp-panel-header {\n"
        f"  background-color: {colors['panel_bg']};\n"
        f"  min-height: {px(34)}px;\n"
        "}")
    rows.append(
        "#sftp-panel-toolbar {\n"
        f"  background-color: {colors['row_bg']};\n"
        "}")
    rows.append(
        "#sftp-file-table, #sftp-file-table listview {\n"
        f"  background-color: {colors['table_bg']};\n"
        "}")
    rows.append(
        "#sftp-file-table > header, #sftp-file-table header {\n"
        f"  background-color: {colors['table_header_bg']};\n"
        "}")
    rows.append(
        "#sftp-file-table header button {\n"
        f"  background-color: {colors['table_header_bg']};\n"
        f"  color: {colors['table_header_text']};\n"
        "  background-image: none;\n"
        "  box-shadow: none;\n"
        "}")
    rows.append(
        "#sftp-status-line {\n"
        f"  background-color: {colors['status_bg']};\n"
        "}")
    rows.append(
        "#sftp-transfers-section {\n"
        f"  background-color: {colors['transfer_bg']};\n"
        "}")
    rows.append(
        "#app-statusbar {\n"
        f"  background-color: {colors['footer_bg']};\n"
        "}")
    rows.append(
        "#app-hpane > separator, #app-vpane > separator,\n"
        "#app-bottom > separator {\n"
        f"  background-color: {colors['separator']};\n"
        "}")
    rows.append(
        "#sftp-panel-title, #sftp-transfers-caption {\n"
        f"  font-size: {px(12)}px;\n"
        "}")
    rows.append(
        "#sftp-path-entry, #sftp-path-entry > text {\n"
        f"  background-color: {colors['field_bg']};\n"
        f"  color: {colors['search_text']};\n"
        f"  border: 1px solid {colors['button_border']};\n"
        f"  border-radius: {px(5)}px;\n"
        f"  min-height: {px(28)}px;\n"
        f"  padding: 0 {px(8)}px;\n"
        "}")
    path_buttons = ("#sftp-up", "#sftp-refresh", "#sftp-upload",
                    "#sftp-download", "#sftp-mkdir")

    def _selectors(names, state=None):
        suffix = f":{state}" if state else ""
        return ", ".join(f"{name}{suffix}" for name in names)

    rows.append(
        f"{_selectors(path_buttons)} {{\n"
        f"  background-color: {colors['button_bg']};\n"
        "  background-image: none;\n"
        f"  border: 1px solid {colors['button_border']};\n"
        f"  border-radius: {px(5)}px;\n"
        f"  color: {colors['button_text']};\n"
        f"  min-height: {px(26)}px;\n"
        f"  min-width: {px(26)}px;\n"
        f"  padding: 0 {px(10)}px;\n"
        "}")
    rows.append(
        "#sftp-up, #sftp-refresh {\n"
        f"  padding: 0 {px(2)}px;\n"
        "}")
    rows.append(
        f"{_selectors(path_buttons, 'hover')} {{\n"
        f"  background-color: {colors['button_hover_bg']};\n"
        "}")
    rows.append(
        f"{_selectors(path_buttons, 'active')} {{\n"
        f"  background-color: {colors['button_active_bg']};\n"
        "}")
    rows.append(
        f"{_selectors(path_buttons, 'disabled')} {{\n"
        f"  background-color: {colors['button_disabled_bg']};\n"
        f"  border-color: {colors['button_disabled_border']};\n"
        f"  color: {colors['button_disabled_text']};\n"
        "}")
    header_buttons = ("#sftp-hidden-toggle", "#sftp-collapse", "#sftp-close")
    rows.append(
        f"{_selectors(header_buttons)} {{\n"
        "  background-color: transparent;\n"
        "  background-image: none;\n"
        "  border: 1px solid transparent;\n"
        "  box-shadow: none;\n"
        f"  color: {colors['header_button_text']};\n"
        f"  font-size: {px(12)}px;\n"
        f"  min-width: {px(26)}px;\n"
        f"  padding: 0 {px(2)}px;\n"
        "}")
    rows.append(
        f"{_selectors(header_buttons, 'hover')} {{\n"
        f"  background-color: {colors['flat_hover_bg']};\n"
        "}")
    rows.append(
        f"{_selectors(header_buttons, 'active')} {{\n"
        f"  background-color: {colors['flat_active_bg']};\n"
        "}")
    rows.append(
        "#sftp-hidden-toggle:checked {\n"
        f"  background-color: {colors['button_bg']};\n"
        f"  color: {colors['button_text']};\n"
        "}")
    toolbar_text_buttons = ("#toolbar-quick-connect", "#toolbar-folder", "#toolbar-tunnels",
                            "#toolbar-settings", "#toolbar-help")
    toolbar_buttons = (*toolbar_text_buttons, "#toolbar-import")
    rows.append(
        f"{_selectors(toolbar_buttons)} {{\n"
        f"  background-color: {colors['button_bg']};\n"
        "  background-image: none;\n"
        f"  border: 1px solid {colors['button_border']};\n"
        f"  border-radius: {px(5)}px;\n"
        f"  color: {colors['button_text']};\n"
        "}")
    rows.append(
        f"{_selectors((*toolbar_text_buttons, '#toolbar-import > button'))} {{\n"
        "  padding-left: 6px;\n"
        "  padding-right: 6px;\n"
        "}")
    rows.append(
        f"{_selectors(toolbar_buttons, 'hover')} {{\n"
        f"  background-color: {colors['button_hover_bg']};\n"
        "}")
    rows.append(
        f"{_selectors(toolbar_buttons, 'active')} {{\n"
        f"  background-color: {colors['button_active_bg']};\n"
        "}")
    rows.append(
        f"{_selectors(toolbar_buttons, 'disabled')} {{\n"
        f"  background-color: {colors['button_disabled_bg']};\n"
        f"  border-color: {colors['button_disabled_border']};\n"
        f"  color: {colors['button_disabled_text']};\n"
        "}")
    rows.append(
        "#toolbar-connect {\n"
        f"  background-color: {colors['primary_bg']};\n"
        "  background-image: none;\n"
        f"  color: {colors['primary_text']};\n"
        "}")
    rows.append(
        "#toolbar-connect:hover {\n"
        f"  background-color: {colors['primary_hover_bg']};\n"
        "}")
    rows.append(
        "#toolbar-connect:active {\n"
        f"  background-color: {colors['primary_active_bg']};\n"
        "}")
    rows.append(
        "#sftp-file-table listview > row {\n"
        f"  min-height: {px(27)}px;\n"
        "  padding-top: 0;\n"
        "  padding-bottom: 0;\n"
        "}")
    rows.append(
        "#sftp-file-table cell {\n"
        "  padding-top: 0;\n"
        "  padding-bottom: 0;\n"
        "}")
    rows.append(
        "#sftp-file-table listview > row:selected {\n"
        f"  background-color: {colors['selection']};\n"
        "}")
    rows.append(
        "#sftp-cell-name, #sftp-cell-size, #sftp-cell-mtime {\n"
        f"  color: {colors['row_text']};\n"
        "}")
    rows.append(
        "#sftp-cell-mode {\n"
        f"  color: {colors['mode_text']};\n"
        "  font-family: monospace;\n"
        "}")
    rows.append(
        "#sftp-file-table listview > row:selected #sftp-cell-name,\n"
        "#sftp-file-table listview > row:selected #sftp-cell-size,\n"
        "#sftp-file-table listview > row:selected #sftp-cell-mtime,\n"
        "#sftp-file-table listview > row:selected #sftp-cell-mode {\n"
        f"  color: {colors['row_selected_text']};\n"
        "}")
    rows.append(
        "#sftp-file-menu button:disabled {\n"
        "  color: alpha(@theme_fg_color, 0.65);\n"
        "}")
    rows.append(
        "#catalog-context-menu label:disabled {\n"
        "  color: alpha(@theme_fg_color, 0.65);\n"
        "}")
    return "\n".join(rows) + "\n"


def icon_px(scale_percent: int | None = None) -> int:
    if scale_percent is None:
        scale_percent = scale_module.current_scale()
    return max(8, int(round(16 * scale_percent / 100.0)))
