import ctypes
import logging
import winreg
from typing import Any, Literal

from core.utils.win32.bindings.user32 import SendMessageTimeoutW
from core.utils.win32.constants import HWND_BROADCAST, SMTO_ABORTIFHUNG, WM_SETTINGCHANGE
from core.utils.win32.registry_keys import PERSONALIZE_KEY

ThemeMode = Literal["light", "dark"]


class ThemeService:
    """Helpers for reading and switching the Windows system theme."""

    @classmethod
    def get_theme_mode(cls) -> ThemeMode:
        """Return the current Windows app theme mode."""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PERSONALIZE_KEY) as key:
                value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return "light" if int(value) else "dark"
        except Exception as exc:
            logging.error("Failed to read Windows theme mode: %s", exc)
            return "dark"

    @staticmethod
    def _broadcast_setting_change() -> bool:
        """Broadcast WM_SETTINGCHANGE to all top-level windows with a hang-safe timeout."""
        try:
            area = ctypes.create_unicode_buffer("ImmersiveColorSet")
            result = ctypes.c_size_t()
            sent = SendMessageTimeoutW(
                HWND_BROADCAST,
                WM_SETTINGCHANGE,
                0,
                ctypes.addressof(area),
                SMTO_ABORTIFHUNG,
                1000,
                ctypes.byref(result),
            )
            return bool(sent)
        except Exception as exc:
            logging.error("Failed to broadcast setting change: %s", exc)
            return False

    @classmethod
    def set_theme_mode(cls, mode: ThemeMode) -> bool:
        """Set Windows system theme mode."""
        value = 1 if mode == "light" else 0
        try:
            access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PERSONALIZE_KEY, access=access) as key:
                previous_apps: tuple[Any, int] | None = None
                try:
                    previous_apps = winreg.QueryValueEx(key, "AppsUseLightTheme")
                except FileNotFoundError:
                    previous_apps = None

                winreg.SetValueEx(key, "AppsUseLightTheme", 0, winreg.REG_DWORD, value)
                try:
                    winreg.SetValueEx(key, "SystemUsesLightTheme", 0, winreg.REG_DWORD, value)
                except Exception:
                    try:
                        if previous_apps is not None:
                            winreg.SetValueEx(key, "AppsUseLightTheme", 0, previous_apps[1], previous_apps[0])
                        else:
                            winreg.DeleteValue(key, "AppsUseLightTheme")
                    except OSError as rollback_exc:
                        logging.error("Failed to roll back AppsUseLightTheme: %s", rollback_exc)
                    raise

            if not cls._broadcast_setting_change():
                logging.warning("Theme set to %s but broadcast notification failed.", mode)
            return True
        except Exception as exc:
            logging.error("Failed to set Windows theme mode to %s: %s", mode, exc)
            return False

    @classmethod
    def toggle_theme_mode(cls) -> ThemeMode | None:
        """Toggle between light and dark theme. Returns the new mode, or None on failure."""
        next_mode: ThemeMode = "light" if cls.get_theme_mode() == "dark" else "dark"
        if cls.set_theme_mode(next_mode):
            return next_mode
        return None
