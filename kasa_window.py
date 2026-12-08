"""
Власне вікно каси (Windows): pywebview на рушії Edge WebView2 — без адресного рядка й вкладок браузера.
У вікні відкривається сторінка /app — наша смужка вкладок: «Каса», «Склад» і каси інших акаунтів цього ПК.

Коли вмикається: зібрана каса на Windows (Kasa.exe), якщо в config.json немає "app_window": false;
запуск .py — лише з CHECKBOX_WINDOW=1. CHECKBOX_WINDOW=0 — завжди браузер. Якщо pywebview або WebView2
недоступні, каса працює як раніше — у браузері.

pywebview займає головний потік (webview.start), тому вебсервер каси в цьому режимі працює в окремому.
Закриття вікна хрестиком ховає його в трей (каса працює далі); «Вийти» в треї чи на сторінці — закриває все.
"""

import os
import sys
import threading

from checkbox_app import BASE_DIR, log

_state = {"window": None, "quitting": False, "failed": False}


def wanted(cfg):
    env = os.environ.get("CHECKBOX_WINDOW")
    if env in ("0", "1"):
        return env == "1"
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return False
    return (cfg or {}).get("app_window", True) is not False


def available():
    try:
        import webview  # noqa: F401
        return True
    except Exception as e:  # noqa — немає pywebview / pythonnet / .NET
        log.info("Власне вікно недоступне (%s) — каса відкриватиметься в браузері", e)
        return False


def active():
    """Вікно вже створено (каса працює в режимі власного вікна)."""
    return _state["window"] is not None and not _state["failed"]


def run(url, title, keep_in_tray, hidden=False, on_closed=None):
    """
    Показати вікно й крутити цикл подій у головному потоці, доки його не закрито (destroy()).
    Повертає False, якщо вікно не вдалося створити (тоді треба відкрити браузер).
    keep_in_tray — є значок у треї: хрестик ховає вікно, а не закриває касу.
    on_closed — викликається, коли вікно закрили (без трея: це вихід з каси).
    """
    try:
        import webview
    except Exception:  # noqa
        return False
    webview.settings["ALLOW_DOWNLOADS"] = True                 # експорт CSV, файли з каси — діалог «Зберегти як»
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True  # «що нового» на GitHub — у браузері
    try:
        w = webview.create_window(title, url, width=1360, height=860, min_size=(960, 600), hidden=hidden,
                                  text_select=True, zoomable=True, background_color="#1D2330")
    except Exception:  # noqa
        log.exception("Не вдалося створити вікно каси")
        return False
    _state["window"] = w

    def closing():
        if _state["quitting"] or not keep_in_tray:
            return True
        threading.Timer(0.05, hide).start()     # не з обробника: він виконується в потоці вікна
        return False

    def closed():
        _state["window"] = None
        if not _state["quitting"] and on_closed:
            threading.Thread(target=on_closed, daemon=True).start()

    w.events.closing += closing
    w.events.closed += closed
    storage = BASE_DIR / "webview"
    try:
        storage.mkdir(parents=True, exist_ok=True)
        log.info("Власне вікно каси: %s%s", url, " (приховане — каса відкрита вкладкою в іншому вікні)" if hidden else "")
        # private_mode=False — localStorage (чернетки, налаштування сторінки) зберігається між запусками
        webview.start(gui="edgechromium", private_mode=False, storage_path=str(storage))
    except Exception:  # noqa — найчастіше немає WebView2 Runtime
        log.exception("Власне вікно не запустилось — відкриваю касу в браузері")
        _state["failed"] = True
        _state["window"] = None
        return False
    return True


def show(tab=None):
    """Показати вікно (з трея / повторний запуск Kasa.exe); tab: "sklad" або адреса каси — відкрити вкладку."""
    w = _state["window"]
    if w is None or _state["failed"]:
        return False
    try:
        w.show()
        w.restore()
        if tab:
            w.evaluate_js(f"window.shellOpen && window.shellOpen({tab!r})")
    except Exception as e:  # noqa
        log.warning("Не вдалося показати вікно каси: %s", e)
        return False
    return True


def hide():
    w = _state["window"]
    if w is not None:
        try:
            w.hide()
        except Exception as e:  # noqa
            log.warning("Не вдалося сховати вікно каси: %s", e)


def destroy():
    """Закрити вікно назовсім (вихід із каси, перезапуск): після цього webview.start() у головному потоці завершиться."""
    _state["quitting"] = True
    w = _state["window"]
    if w is not None:
        try:
            w.destroy()
        except Exception as e:  # noqa
            log.warning("Не вдалося закрити вікно каси: %s", e)
