"""In-app UI actions the Copilot may ask the client to perform (SSE ``action``).

The backend never executes anything: it emits a validated action and the
client applies it.  Allowlist only:

  set_theme      {theme: light|dark}        applied immediately, client offers Undo
  navigate       {path}                     rendered as a button the user taps
  open_settings  {section}                  button -> /settings#<section>

Never: billing changes, deletions, trades, sending messages.  Anything that
does not validate is dropped (validate() returns None).
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

ACTION_TYPES = ("set_theme", "navigate", "open_settings")
THEMES = ("light", "dark")

# Real, user-facing routes (frontend/src/app/**/page.tsx, no admin / dynamic
# community pages).  Keep in sync with frontend/src/lib/copilot-actions.ts.
NAV_PATHS = frozenset({
    "/", "/about", "/alerts", "/auth", "/auth/forgot-password", "/backtest", "/backtest/classic",
    "/community", "/compare", "/copilot", "/dividends", "/earnings", "/game", "/glossary", "/help",
    "/ideas-lab", "/markets", "/markets/movers", "/methodology", "/monitor", "/notifications", "/outlook",
    "/portfolio", "/pricing", "/privacy", "/research", "/screener", "/settings", "/settings/notifications",
    "/settings/profile", "/status", "/stocks", "/terms", "/watchlist",
})
_STOCK_PATH = re.compile(r"^/stocks/[A-Z][A-Z0-9.\-]{0,9}$")

# Section ids on /settings (SettingsCard id=...).
SETTINGS_SECTIONS: Dict[str, str] = {
    "appearance": "Appearance", "profile": "Profile", "security": "Passkeys & Security",
    "copilot": "AI Copilot", "billing": "Billing & Subscription", "notifications": "Notifications",
    "brokerage": "Brokerage",
}

PAGE_LABELS: Dict[str, str] = {
    "/": "Home", "/alerts": "Alerts", "/auth": "Sign in", "/auth/forgot-password": "Reset password",
    "/backtest": "Backtest", "/backtest/classic": "Classic backtest", "/community": "Community",
    "/compare": "Compare", "/copilot": "Copilot", "/dividends": "Dividend calendar",
    "/earnings": "Earnings calendar", "/game": "CoinRealm", "/glossary": "Glossary", "/help": "Help center",
    "/ideas-lab": "Ideas Lab", "/markets": "Markets", "/markets/movers": "Market movers",
    "/methodology": "Methodology", "/monitor": "Global Monitor", "/notifications": "Notifications",
    "/outlook": "Outlook", "/portfolio": "Portfolio", "/pricing": "Pricing", "/research": "Research",
    "/screener": "Screener", "/settings": "Settings", "/settings/notifications": "Notification settings",
    "/settings/profile": "Profile", "/status": "System status", "/stocks": "Stocks", "/watchlist": "Watchlist",
    "/about": "About", "/privacy": "Privacy", "/terms": "Terms",
}


def path_allowed(path: str) -> bool:
    return isinstance(path, str) and (path in NAV_PATHS or bool(_STOCK_PATH.match(path)))


def set_theme(theme: str) -> Optional[Dict[str, Any]]:
    return validate({"type": "set_theme", "theme": theme})


def navigate(path: str, label: Optional[str] = None) -> Optional[Dict[str, Any]]:
    return validate({"type": "navigate", "path": path, "label": label})


def open_settings(section: str) -> Optional[Dict[str, Any]]:
    return validate({"type": "open_settings", "section": section})


def validate(action: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalized copy of an allowlisted action, or None."""
    if not isinstance(action, dict):
        return None
    kind = action.get("type")
    if kind == "set_theme":
        theme = action.get("theme")
        if theme not in THEMES:
            return None
        return {"type": "set_theme", "theme": theme, "label": f"Switched to {theme} mode"}
    if kind == "navigate":
        path = action.get("path")
        if not path_allowed(path):
            return None
        label = action.get("label") or f"Open {PAGE_LABELS.get(path, path)}"
        return {"type": "navigate", "path": path, "label": str(label)[:60]}
    if kind == "open_settings":
        section = action.get("section")
        if section not in SETTINGS_SECTIONS:
            return None
        return {"type": "open_settings", "section": section, "path": f"/settings#{section}",
                "label": f"Open {SETTINGS_SECTIONS[section]} settings"}
    return None
