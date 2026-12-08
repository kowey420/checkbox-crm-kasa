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

    def __init__(self, db, lock, get_config, on_inbox=None, on_goods=None, on_stock=None):
        self.db, self.lock, self.get_config = db, lock, get_config
        self.on_stock = on_stock          # залишки точки з хмари (абсолютні) → у касу (App.apply_cloud_stock)
        self.on_goods = on_goods          # застосувати в касі картки, змінені в хмарі (App.apply_cloud_goods)
        self.on_inbox = on_inbox          # провести в касі документ складу для цієї точки (App.apply_cloud_doc)
        self.client = None
        self._wake = threading.Event()
        self._stop = False
        self.state = {"ok": None, "error": None, "last_push": None, "whoami": None, "pushing": False}
        self.on_whoami = None             # каса запам'ятовує назву / роль / точку акаунта (реєстр акаунтів)
        self.thread = None
        self.sent_count = 0               # скільки записів черги прийняла хмара (для підсумку синхронізації)

    def _seen_whoami(self, who):
        if self.on_whoami and who:
            try:
                self.on_whoami(who)
            except Exception:  # noqa — лише для відображення, не повинно заважати синхронізації
                log.exception("Не вдалося запам'ятати дані акаунта")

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
        """Хмара працює лише в режимі обліку «Онлайн-база» і з заповненими налаштуваннями."""
        return self.get_config().get("goods_mode") == "cloud" and self._client().configured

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
                if self.enabled and self.db.meta("cloud_enabled") is None:
                    # налаштування є (напр. config.json перенесли на інший ПК чи в нову папку), а база каси нова —
                    # підключаємося самі: перевірка, довідник і початкові залишки точки
                    try:
                        self.test()
                        log.info("Хмарна база: підключено автоматично за налаштуваннями з config.json")
                    except CloudError as e:
                        self.state.update(ok=False, error=str(e))
                        log.warning("Хмарна база: автоматичне підключення не вдалося: %s", e)
                if self.enabled and self.db.meta("cloud_enabled") == "1":
                    self.push()                          # у фоні — лише відправка черги (мережа поза блокуванням)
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
        self._seen_whoami(who)
        wh = (who.get("warehouse") or {}).get("id")
        prev = self.db.meta("cloud_initial_wh")
        if wh and prev and prev != wh:
            self.reattach(who)
            with self.lock:
                self.db.set_meta("cloud_enabled", "1")
        elif wh and prev != wh:
            # перше підключення до точки: хмара — головна для карток, що в ній уже є (ціни складу не перетираємо),
            # тож спершу забираємо її довідник у касу, а надсилаємо лише товари, яких у хмарі ще немає
            r = c.rpc("kasa_pull", {"since": None}) or {}
            cloud = [g for g in r.get("goods") or [] if not g.get("deleted")]
            if self.on_goods and cloud:
                self.on_goods(cloud)                       # сам бере lock
            codes = {str(g.get("code") or "").strip() for g in cloud}
            stock = r.get("stock") or []
            if stock and self.on_stock:                    # точка вже має залишки в хмарі — беремо їх, не перетираємо
                self.on_stock(stock)
            with self.lock:
                self.mark_goods_sent([g for g in self.db.all_goods_for_cloud() if str(g.get("code") or "").strip() in codes])
                if r.get("server_time"):
                    self.db.set_meta("cloud_goods_since", r["server_time"])
                self.db.set_meta("cloud_enabled", "1")
                self.ensure_initial(who, send_stock=not stock)
            if self.db.meta("cloud_inbox_seq") is None:
                self.pull_inbox()                           # відлік документів складу — з моменту підключення
        else:
            with self.lock:
                self.db.set_meta("cloud_enabled", "1")
        self.wake()
        return who

    def check_point(self):
        """
        Чи не перевели касу на іншу точку (склад / адмін у «Склади й каси»). Перевіряється на кожну синхронізацію:
        один запит kasa_whoami. Якщо переведено — reattach (підсумок у state["moved"]).
        """
        who = self._client().rpc("kasa_whoami")
        self.state.update(whoami=who, ok=True, error=None)
        self._seen_whoami(who)
        w = who.get("warehouse") or {}
        if not w.get("id"):
            raise CloudError("Касі не призначено точку — оберіть її в клієнті складу («Склади й каси»)", fatal=True)
        prev = self.db.meta("cloud_initial_wh")
        if prev and prev != w["id"]:
            self.reattach(who)

    def reattach(self, who):
        """
        Касу перевели на іншу точку. Спершу — своя черга (чеки й документи з попередньої точки підуть туди: у них
        записано склад). Потім з хмари — довідник з цінами нової точки й її залишки повністю (товари, яких там
        немає, — 0). Початкові залишки каси на нову точку не шлемо: вони лишились на попередній.
        Документи складу — відлік заново з поточного моменту (усе попереднє вже в залишках точки).
        """
        new = who["warehouse"]["id"]
        old = self.db.meta("cloud_initial_wh")
        self.push()
        with self.lock:
            self.db.set_meta("cloud_goods_since", None)
        changed, stock = self.pull_goods() or (0, [])
        n = self.on_stock(stock, full=True) if self.on_stock else 0
        with self.lock:
            self.db.set_meta("cloud_initial_wh", new)
            self.db.set_meta("cloud_inbox_seq", None)
        self.pull_inbox()                                  # лише запам'ятати, де кінець (baseline)
        self.state["moved"] = {"to": who["warehouse"].get("name") or "?", "goods": changed, "stock": n}
        log.info("Хмарна база: касу переведено на точку «%s» (%s → %s): карток %d, залишків %d",
                 who["warehouse"].get("name"), old, new, changed, n)

    def ensure_initial(self, who, send_stock=True):
        """Перше підключення каси до точки: увесь довідник і початкові залишки — у чергу (один раз на точку)."""
        wh = (who.get("warehouse") or {}).get("id")
        if not wh or self.db.meta("cloud_initial_wh") == wh:
            return
        goods = self.db.all_goods_for_cloud()
        self.queue_changed_goods(force=True)          # лише ті, яких у хмарі ще немає (решту позначено надісланими)
        lines = [{"code": g["code"], "name": g["name"], "qty": int(g["count"]), "is_weight": bool(g["is_weight"])}
                 for g in goods if g.get("count") is not None and str(g.get("code") or "").strip()] if send_stock else []
        if lines:
            self.db.cloud_enqueue("doc", doc_id(self.db.device_id(), "initial", wh), {
                "id": doc_id(self.db.device_id(), "initial", wh), "kind": "INVENTORY", "party": "Початкові залишки з каси",
                "lines": lines, "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "device": self.db.device_id()})
        self.db.set_meta("cloud_initial_wh", wh)
        log.info("Хмарна база: початкові залишки точки (%d позицій) — у черзі; товарів у касі %d", len(lines), len(goods))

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
                self.sent_count += len(part)
            for i in (i for i in items if i["kind"] == "doc"):
                try:
                    res = c.rpc("kasa_post_document", {"doc": i["payload"]}) or {}
                    neg = res.get("negative") or []
                    if neg:
                        log.warning("Хмарна база: після документа %s мінусовий залишок — %s", i["payload"].get("kind"),
                                    ", ".join(f"{n.get('name')} ({(n.get('qty') or 0) / 1000:g})" for n in neg))
                except CloudError as e:
                    if not self._failed([i], e):
                        return
                    continue
                with self.lock:
                    self.db.cloud_done([i])
                self.sent_count += 1
            self.state.update(ok=True, error=None, last_push=datetime.now().isoformat(timespec="seconds"))
        finally:
            self.state["pushing"] = False

    def pending_stock(self):
        """
        Документи в черзі, яких хмара ще не бачила: code → зміна залишку точки (у тисячних).
        Коди з неперевірною зміною (INVENTORY — фактичний залишок) — у другому наборі: їх із хмарою не звіряємо.
        """
        sign = {"SALE": -1, "WRITEOFF": -1, "TRANSFER": -1, "RETURN": 1, "SUPPLY": 1}
        wh = self.db.meta("cloud_initial_wh")
        delta, skip = {}, set()
        for i in self.db.cloud_outbox(limit=100000):
            d = i["payload"] if i["kind"] == "doc" else None
            if not d or (d.get("warehouse_id") and wh and d["warehouse_id"] != wh):
                continue
            k = str(d.get("kind") or "").upper()
            for ln in d.get("lines") or []:
                code = str(ln.get("code") or "").strip()
                if not code:
                    continue
                if k == "INVENTORY":
                    skip.add(code)
                elif k in sign:
                    delta[code] = delta.get(code, 0) + sign[k] * int(ln.get("qty") or 0)
        return delta, skip

    def stock_of(self, codes, timeout=3):
        """Поточний залишок точки в хмарі для цих кодів (з урахуванням ще не відправленої черги каси)."""
        with self.lock:
            delta, skip = self.pending_stock()
        rows = self._client().rpc("kasa_stock_of", {"codes": list(codes)}, timeout=timeout) or []
        return {str(r["code"]).strip(): int(r.get("qty") or 0) + delta.get(str(r["code"]).strip(), 0)
                for r in rows if str(r.get("code") or "").strip() not in skip}

    # ---- довідник із хмари: ціни, назви, штрихкоди, нові товари ----
    def pull_goods(self):
        """
        Картки, змінені в хмарі після попереднього разу (склад, адмін, інша каса), — у касу й далі в Checkbox.
        Перший раз — увесь довідник (застосовуються лише відмінності). Товари, правка яких ще в черзі каси, не
        чіпаємо: спершу піде правка каси, а її результат повернеться наступним разом.
        """
        if not self.on_goods:
            return
        since = self.db.meta("cloud_goods_since")
        try:
            r = self._client().rpc("kasa_pull", {"since": since}) or {}
        except CloudError as e:
            if "немає функцій" in str(e):
                self.state["schema_old"] = True
                return
            raise
        goods = r.get("goods") or []
        changed = 0
        if goods:
            with self.lock:
                queued = {i["id"][6:] for i in self.db.cloud_outbox(5000) if i["kind"] == "goods"}
            changed = self.on_goods([g for g in goods if str(g.get("code") or "").strip() not in queued])
            if changed:
                log.info("Хмарна база: змінених карток застосовано в касі — %d", changed)
        if r.get("server_time"):
            with self.lock:
                self.db.set_meta("cloud_goods_since", r["server_time"])
        return changed, r.get("stock") or []

    def sync_now(self):
        """
        Кнопка «Синхронізувати» (режим «Онлайн-база»): черга каси → хмара; з хмари — картки й ціни, документи
        складу для цієї точки й залишки точки. Мережа — поза блокуванням каси: продаж не чекає.
        """
        sent0 = self.sent_count
        self.state["moved"] = None
        if self.db.meta("cloud_enabled") != "1":
            self.test()                                    # сам переведе касу, якщо точку змінили
        else:
            self.check_point()
        moved = self.state.get("moved") or {}
        with self.lock:
            self.queue_changed_goods()
        self.push()
        with self.lock:
            left = self.db.cloud_queue_stats()
        if self.state.get("ok") is False and left["queue"]:
            raise CloudError(self.state.get("error") or "не вдалося відправити чергу", net_error=True)
        goods, stock = self.pull_goods() or (0, [])
        inbox = self.pull_inbox() or 0
        st = 0
        if self.on_stock and stock and not left["queue_docs"]:     # свої документи ще не в хмарі — залишки не чіпаємо
            st = self.on_stock(stock)
        res = {"sent": self.sent_count - sent0, "goods": goods + moved.get("goods", 0), "inbox": inbox,
               "stock": st + moved.get("stock", 0), "queue": left["queue"], "queue_errors": left["queue_errors"],
               "moved_to": moved.get("to")}
        log.info("Синхронізація з онлайн-базою: %s", res)
        return res

    def mark_goods_sent(self, goods_rows):
        """Після застосування хмарних карток — запам'ятати їх як надіслані, щоб не відсилати назад те саме."""
        for g in goods_rows:
            p = good_payload(g)
            if p["code"]:
                h = hashlib.sha1(json.dumps(p, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                self.db.con.execute("INSERT OR REPLACE INTO cloud_goods_sent VALUES (?,?,?)",
                                    (p["code"], h, datetime.now().isoformat(timespec="seconds")))
        self.db.con.commit()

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
        return applied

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
