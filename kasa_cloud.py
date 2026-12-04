"""
Хмарна база каси (Supabase / PostgreSQL).

Каса працює так само без інтернету: усе, що змінює товари й залишки, спершу пишеться в локальну
чергу (таблиця cloud_outbox у checkbox.db), а фоновий потік відправляє її в Supabase, щойно є зв'язок.
Документ має сталий id (uuid), тож повторна відправка після обриву зв'язку не дублює рух у хмарі.

Що йде в хмару (етап 1 — хмара як дзеркало, Checkbox лишається як є):
  • довідник товарів (усі зміни — з синхронізації Checkbox і з картки товару);
  • початкові залишки точки (один раз — інвентаризацією за поточними залишками каси);
  • продажі й повернення (чеки цієї каси), поставки, списання, правка залишку в картці.

Звертання до бази — лише через функції kasa_* (див. cloud/supabase_schema.sql): вони перевіряють роль
користувача й проводять документ атомарно.
"""

import hashlib
import json
import logging
import re
import threading
import time
import urllib.parse
import uuid
from datetime import datetime

from checkbox_app import DATA_DIR, net

log = logging.getLogger("kasa")

NS = uuid.UUID("6f1f2a5e-6b8e-4b7a-9a3c-1c2d3e4f5a6b")   # простір імен для сталих id документів
PUSH_EVERY = 15          # с між спробами відправити чергу
BATCH_GOODS = 200        # товарів за один виклик kasa_upsert_goods


class CloudError(Exception):
    """Помилка хмарної бази. fatal — дані не приймуться й з повтором (роль, формат), net — немає зв'язку."""

    def __init__(self, message, fatal=False, net_error=False):
        super().__init__(message)
        self.fatal, self.net_error = fatal, net_error


def clean_url(url):
    """Адреса проєкту: з Supabase часто копіюють разом із /rest/v1/ чи /auth/v1 — лишаємо лише https://xxx.supabase.co."""
    url = re.sub(r"\s+", "", str(url or "")).rstrip("/")
    url = re.sub(r"/(rest|auth)/v1(/.*)?$", "", url, flags=re.I).rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    return url


def doc_id(*parts):
    return str(uuid.uuid5(NS, ":".join(str(p) for p in parts)))


def good_payload(g):
    """Товар каси → рядок для kasa_upsert_goods."""
    barcodes = [b for b in [g.get("barcode")] + list(g.get("barcodes") or []) if b]
    return {"code": str(g.get("code") or "").strip(), "name": g.get("name") or "",
            "barcodes": list(dict.fromkeys(barcodes)), "uktzed": g.get("uktzed") or None,
            "is_weight": bool(g.get("is_weight")), "price": int(g.get("price") or 0),
            "tax_codes": [int(t) for t in (g.get("tax_codes") or [])],
            "group_name": g.get("group_name") or None,
            "cost": g.get("cost"), "supplier": g.get("supplier") or None,
            "track_stock": g.get("count") is not None, "deleted": False}


class CloudClient:
    """Supabase: вхід користувача (email + пароль) і виклик функцій kasa_* через REST (PostgREST)."""

    def __init__(self, url, key, email, password):
        self.url = clean_url(url)
        self.key, self.email, self.password = (key or "").strip(), (email or "").strip(), password or ""
        self.http = net.Session()
        self.token = None
        self._tok_file = DATA_DIR / "cloud_token.json"
        self._tok_key = hashlib.sha256(f"{self.url}|{self.email}|{self.password}".encode()).hexdigest()
        self._restore()

    @property
    def configured(self):
        return bool(self.url and self.key and self.email and self.password)

    # ---- токен ----
    def _restore(self):
        try:
            t = json.loads(self._tok_file.read_text(encoding="utf-8"))
            if t.get("key") == self._tok_key:
                self.token = t
        except (OSError, ValueError):
            pass

    def _save(self, data):
        self.token = {"key": self._tok_key, "access_token": data["access_token"],
                      "refresh_token": data.get("refresh_token"),
                      "expires_at": data.get("expires_at") or time.time() + int(data.get("expires_in") or 3600)}
        try:
            self._tok_file.write_text(json.dumps(self.token), encoding="utf-8")
        except OSError as e:
            log.warning("Не вдалося зберегти токен хмарної бази: %s", e)

    def _auth(self, grant, body):
        try:
            r = self.http.request("POST", f"{self.url}/auth/v1/token?grant_type={grant}", json=body,
                                  headers={"apikey": self.key}, timeout=20)
        except net.RequestException as e:
            raise CloudError(str(e), net_error=True)
        if r.status_code >= 400:
            msg = _err_text(r)
            raise CloudError(f"Вхід у хмарну базу не вдався: {msg}", fatal=r.status_code in (400, 401, 403))
        self._save(r.json())

    def sign_in(self):
        self._auth("password", {"email": self.email, "password": self.password})
        log.info("Хмарна база: вхід як %s", self.email)

    def _ensure_token(self):
        if self.token and self.token.get("expires_at", 0) - 60 > time.time():
            return
        if self.token and self.token.get("refresh_token"):
            try:
                return self._auth("refresh_token", {"refresh_token": self.token["refresh_token"]})
            except CloudError as e:
                if e.net_error:
                    raise
        self.sign_in()

    # ---- виклик функції ----
    def rpc(self, name, args=None, timeout=60):
        if not self.configured:
            raise CloudError("Хмарну базу не налаштовано", fatal=True)
        for attempt in range(2):
            self._ensure_token()
            try:
                r = self.http.request("POST", f"{self.url}/rest/v1/rpc/{urllib.parse.quote(name)}", json=args or {},
                                      headers={"apikey": self.key, "Authorization": f"Bearer {self.token['access_token']}"},
                                      timeout=timeout)
            except net.RequestException as e:
                raise CloudError(str(e), net_error=True)
            if r.status_code == 401 and attempt == 0:      # токен відкликали — увійти заново
                self.token = None
                continue
            if r.status_code >= 400:
                body = _err_json(r)
                # 22023/42501/P0001 — дані чи права: повтор не допоможе; 5xx/429 — спробуємо пізніше
                fatal = r.status_code in (400, 403, 404) or body.get("code") in ("22023", "42501", "P0001", "PGRST202")
                raise CloudError(_err_text(r), fatal=fatal)
            return r.json() if r.content else None
        raise CloudError("Хмарна база не прийняла вхід", fatal=True)


def _err_json(r):
    try:
        d = r.json()
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _err_text(r):
    d = _err_json(r)
    msg = d.get("message") or d.get("msg") or d.get("error_description") or d.get("error") or r.text[:300]
    if d.get("code") == "PGRST202":
        msg = "у базі немає функцій каси — виконайте cloud/supabase_schema.sql у SQL Editor"
    return f"HTTP {r.status_code}: {msg}"


class CloudSync:
    """Фонова відправка черги. Усі звертання до checkbox.db — під lock (як і решта каси)."""

    def __init__(self, db, lock, get_config, on_inbox=None):
        self.db, self.lock, self.get_config = db, lock, get_config
        self.on_inbox = on_inbox          # провести в касі документ складу для цієї точки (App.apply_cloud_doc)
        self.client = None
        self._wake = threading.Event()
        self._stop = False
        self.state = {"ok": None, "error": None, "last_push": None, "whoami": None, "pushing": False}
        self.thread = None

    # ---- налаштування ----
    def _client(self):
        cfg = self.get_config()
        want = (clean_url(cfg.get("cloud_url")), (cfg.get("cloud_key") or "").strip(),
                (cfg.get("cloud_email") or "").strip(), cfg.get("cloud_password") or "")
        if not self.client or (self.client.url, self.client.key, self.client.email, self.client.password) != want:
            self.client = CloudClient(*want)
        return self.client

    @property
    def enabled(self):
        return self._client().configured

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._loop, name="cloud-sync", daemon=True)
            self.thread.start()

    def wake(self):
        self.start()
        self._wake.set()

    def stop(self):
        self._stop = True
        self._wake.set()

    def _loop(self):
        time.sleep(5)
        while not self._stop:
            try:
                if self.enabled and self.db.meta("cloud_enabled") == "1":
                    with self.lock:
                        self.queue_changed_goods()       # зміни довідника (з Checkbox і з картки)
                    self.push()
                    self.pull_inbox()
            except Exception as e:                    # noqa — потік не має падати
                log.exception("Хмарна база: помилка фонової відправки: %s", e)
            self._wake.wait(PUSH_EVERY)
            self._wake.clear()

    # ---- перевірка підключення ----
    def test(self):
        c = self._client()
        if not c.configured:
            raise CloudError("Вкажіть адресу проєкту, ключ, email і пароль", fatal=True)
        c.token = None
        who = c.rpc("kasa_whoami")
        self.state.update(whoami=who, ok=True, error=None)
        with self.lock:
            self.db.set_meta("cloud_enabled", "1")
            self.ensure_initial(who)
        self.wake()
        return who

    def ensure_initial(self, who):
        """Перше підключення каси до точки: увесь довідник і початкові залишки — у чергу (один раз на точку)."""
        wh = (who.get("warehouse") or {}).get("id")
        if not wh or self.db.meta("cloud_initial_wh") == wh:
            return
        goods = self.db.all_goods_for_cloud()
        self.queue_changed_goods(force=True)
        lines = [{"code": g["code"], "name": g["name"], "qty": int(g["count"]), "is_weight": bool(g["is_weight"])}
                 for g in goods if g.get("count") is not None and str(g.get("code") or "").strip()]
        if lines:
            self.db.cloud_enqueue("doc", doc_id(self.db.device_id(), "initial", wh), {
                "id": doc_id(self.db.device_id(), "initial", wh), "kind": "INVENTORY", "party": "Початкові залишки з каси",
                "lines": lines, "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "device": self.db.device_id()})
        self.db.set_meta("cloud_initial_wh", wh)
        log.info("Хмарна база: у черзі довідник (%d товарів) і початкові залишки точки (%d позицій)", len(goods), len(lines))

    def queue_changed_goods(self, force=False):
        """Товари, змінені після останньої відправки (порівняння відбитків) — у чергу."""
        if not force and self.db.meta("cloud_enabled") != "1":
            return 0
        sent = self.db.cloud_goods_hashes()
        n = 0
        for g in self.db.all_goods_for_cloud():
            p = good_payload(g)
            if not p["code"] or not p["name"]:
                continue
            h = hashlib.sha1(json.dumps(p, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if sent.get(p["code"]) != h:
                self.db.cloud_enqueue("goods", "goods:" + p["code"], dict(p, _hash=h))
                n += 1
        if n:
            log.info("Хмарна база: змінених товарів у черзі — %d", n)
        return n

    # ---- відправка ----
    def push(self):
        with self.lock:
            items = self.db.cloud_outbox(limit=500)
        if not items:
            return
        self.state["pushing"] = True
        try:
            c = self._client()
            goods = [i for i in items if i["kind"] == "goods"]
            for k in range(0, len(goods), BATCH_GOODS):          # спершу товари — документи посилаються на коди
                part = goods[k:k + BATCH_GOODS]
                payload = [{kk: vv for kk, vv in i["payload"].items() if kk != "_hash"} for i in part]
                try:
                    c.rpc("kasa_upsert_goods", {"goods": payload})
                except CloudError as e:
                    if not self._failed(part, e):
                        return
                    continue
                with self.lock:
                    self.db.cloud_done(part, goods=True)
            for i in (i for i in items if i["kind"] == "doc"):
                try:
                    c.rpc("kasa_post_document", {"doc": i["payload"]})
                except CloudError as e:
                    if not self._failed([i], e):
                        return
                    continue
                with self.lock:
                    self.db.cloud_done([i])
            self.state.update(ok=True, error=None, last_push=datetime.now().isoformat(timespec="seconds"))
        finally:
            self.state["pushing"] = False

    # ---- вхідні: документи складу для цієї точки ----
    def pull_inbox(self):
        """
        Переміщення на точку, приймання / списання / інвентаризація, які провів склад для цієї точки, —
        у залишки каси (і в Checkbox). Перше підключення лише запам'ятовує, де кінець: усе попереднє вже
        враховано в «Початкових залишках».
        """
        if not self.on_inbox:
            return
        c = self._client()
        after = self.db.meta("cloud_inbox_seq")
        baseline = after is None
        after = int(after or 0)
        applied = 0
        while True:
            try:
                docs = c.rpc("kasa_inbox", {"after": after, "lim": 100}) or []
            except CloudError as e:
                if "немає функцій" in str(e):              # стара схема без kasa_inbox
                    self.state["schema_old"] = True
                    return
                raise
            for d in docs:
                if not baseline:
                    self.on_inbox(d)
                    applied += 1
                after = max(after, int(d["seq"]))
                with self.lock:
                    self.db.set_meta("cloud_inbox_seq", str(after))
            if len(docs) < 100:
                break
        if baseline:
            with self.lock:
                self.db.set_meta("cloud_inbox_seq", str(after))
            log.info("Хмарна база: документи складу — відлік із №%d (попередні враховано в початкових залишках)", after)
        elif applied:
            log.info("Хмарна база: проведено документів складу для цієї точки — %d", applied)

    def _failed(self, items, e):
        """True — пропустити ці записи й іти далі; False — зупинити цей прохід (немає зв'язку)."""
        with self.lock:
            self.db.cloud_error(items, str(e))
        self.state.update(ok=False, error=str(e))
        if e.net_error or not e.fatal:
            log.info("Хмарна база недоступна, повторю пізніше: %s", e)
            return False
        log.warning("Хмарна база не прийняла %s: %s", ", ".join(i["id"] for i in items[:5]), e)
        return True

    def status(self):
        with self.lock:
            q = self.db.cloud_queue_stats()
        cfg = self.get_config()
        return {"configured": self.enabled, "url": (cfg.get("cloud_url") or "").strip(), **q,
                **{k: v for k, v in self.state.items() if k != "pushing"}, "pushing": self.state["pushing"]}
