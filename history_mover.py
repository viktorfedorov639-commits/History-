import random
import threading
import time

from base_plugin import BasePlugin, MenuItemData, MenuItemType
from client_utils import get_messages_controller, send_request
from java.lang import Integer, Long
from org.telegram.tgnet import TLRPC
from ui.bulletin import BulletinHelper

try:
    from android_utils import run_on_ui_thread
except Exception:  # pragma: no cover
    run_on_ui_thread = None

__id__ = "history_mover"
__name__ = "History Mover"
__description__ = "Пересылает историю чата в другой чат по порядку, с разделителями дат"
__author__ = "Leyzyy"
__version__ = "0.1.1"
__app_version__ = ">=12.5.1"
__sdk_version__ = ">=1.4.3.6"

# Свои сообщения пересылаются со скрытым автором (выглядят как обычные твои, их можно
# редактировать). Чужие пересылаются с подписью "Переслано от ...".
HIDE_AUTHOR_FOR_MY_MESSAGES = True
# Размер пачки (максимум Telegram за один запрос - 100)
BATCH = 100
# Пауза между запросами, секунд
PAUSE = 1.5

MONTHS = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]
WEEKDAYS = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]



def jlist(x):
    """Java-коллекции в плагинах не итерируются напрямую - читаем через size()/get()."""
    if x is None:
        return []
    try:
        return [x.get(i) for i in range(x.size())]
    except Exception:
        return list(x)


def day_key(ts):
    t = time.localtime(ts)
    return (t.tm_year, t.tm_yday)


def day_label(ts):
    t = time.localtime(ts)
    return "📅 %d %s %d, %s" % (t.tm_mday, MONTHS[t.tm_mon - 1], t.tm_year, WEEKDAYS[t.tm_wday])


def call(req, timeout=90):
    """Синхронный вызов сырого запроса. Возвращает (ответ, текст_ошибки)."""
    while True:
        ev = threading.Event()
        box = {}

        def cb(response, error):
            box["r"] = response
            box["e"] = error
            ev.set()

        send_request(req, cb)
        if not ev.wait(timeout):
            return None, "TIMEOUT"
        err = box.get("e")
        if err is not None:
            text = str(getattr(err, "text", err))
            if text.startswith("FLOOD_WAIT_"):
                try:
                    wait = int(text.rsplit("_", 1)[1])
                except Exception:
                    wait = 30
                time.sleep(wait + 1)
                continue  # тот же random_id - повтор безопасен
            return None, text
        return box.get("r"), None


def apply_updates(resp):
    """Сырые ответы приложение само не обрабатывает - отдаём их контроллеру,
    чтобы новые сообщения сразу появились в чате."""
    try:
        if resp is not None and isinstance(resp, TLRPC.Updates):
            get_messages_controller().processUpdates(resp, False)
    except Exception:
        pass


def rnd():
    return random.getrandbits(63)


class HistoryMoverPlugin(BasePlugin):
    def on_plugin_load(self):
        self.source_id = None
        self.target_id = None
        self.stop_flag = False
        self.running = False
        self.progress = {}

        items = [
            ("hm_src", "Копирование: этот чат = источник", self.on_set_source),
            ("hm_dst", "Копирование: этот чат = цель", self.on_set_target),
            ("hm_test", "Копирование: тест (20 сообщений)", self.on_test),
            ("hm_all", "Копирование: всё / продолжить", self.on_all),
            ("hm_stop", "Копирование: стоп", self.on_stop),
            ("hm_reset", "Копирование: сбросить прогресс", self.on_reset),
        ]
        for item_id, text, handler in items:
            self.add_menu_item(
                MenuItemData(
                    menu_type=MenuItemType.CHAT_ACTION_MENU,
                    item_id=item_id,
                    text=text,
                    on_click=handler,
                )
            )
        self.log("History Mover loaded")

    # ---------- утилиты ----------
    def info(self, text):
        self.log(text)
        try:
            if run_on_ui_thread is not None:
                run_on_ui_thread(lambda: BulletinHelper.show_info(text))
            else:
                BulletinHelper.show_info(text)
        except Exception as e:
            self.log("bulletin error: %s" % e)

    def dialog_id(self, ctx):
        for k in ("dialog_id", "dialogId", "did"):
            try:
                v = ctx.get(k)
            except Exception:
                v = None
            if v:
                return int(v)
        try:
            self.info("Не нашёл id чата. Ключи: %s" % list(ctx.keys()))
        except Exception:
            self.info("Не нашёл id чата")
        return None

    # ---------- пункты меню ----------
    def on_set_source(self, ctx):
        did = self.dialog_id(ctx)
        if did:
            self.source_id = did
            self.info("Источник выбран: %s" % did)

    def on_set_target(self, ctx):
        did = self.dialog_id(ctx)
        if did:
            self.target_id = did
            self.info("Цель выбрана: %s" % did)

    def on_test(self, ctx):
        self.start(20)

    def on_all(self, ctx):
        self.start(0)

    def on_stop(self, ctx):
        self.stop_flag = True
        self.info("Останавливаю после текущей пачки...")

    def on_reset(self, ctx):
        self.progress = {}
        self.info("Прогресс сброшен")

    def start(self, limit):
        if self.running:
            self.info("Копирование уже идёт")
            return
        if not self.source_id or not self.target_id:
            self.info("Сначала выбери источник и цель (меню чата)")
            return
        if self.source_id == self.target_id:
            self.info("Источник и цель совпадают")
            return
        self.stop_flag = False
        self.running = True
        threading.Thread(target=self.worker, args=(limit,), daemon=True).start()

    # ---------- основная работа ----------
    def worker(self, limit):
        try:
            self.run(limit)
        except Exception as e:
            self.info("Ошибка: %s" % e)
        finally:
            self.running = False

    def run(self, limit):
        mc = get_messages_controller()
        src_peer = mc.getInputPeer(self.source_id)
        dst_peer = mc.getInputPeer(self.target_id)
        key = (self.source_id, self.target_id)
        st = self.progress.setdefault(key, {"last_id": 1, "day": None, "done": 0})
        sent_now = 0
        self.info("Старт. Уже переслано ранее: %d" % st["done"])

        while not self.stop_flag:
            req = TLRPC.TL_messages_getHistory()
            req.peer = src_peer
            req.offset_id = st["last_id"]
            req.offset_date = 0
            req.add_offset = -BATCH
            req.limit = BATCH
            req.max_id = 0
            req.min_id = 0
            req.hash = 0
            resp, err = call(req)
            if err:
                self.info("Не удалось прочитать историю: %s" % err)
                return

            batch = []
            for m in jlist(resp.messages):
                if m.id <= st["last_id"]:
                    continue
                batch.append(m)
            batch.sort(key=lambda x: x.id)
            if not batch:
                self.info("Готово! Переслано сообщений: %d" % st["done"])
                return

            batch_max = batch[-1].id
            run_ids = []
            run_hide = None
            limit_hit = False

            def flush():
                if not run_ids:
                    return True
                ok = self.forward(src_peer, dst_peer, run_ids, run_hide)
                if ok:
                    st["last_id"] = run_ids[-1]
                    st["done"] += len(run_ids)
                return ok

            for m in batch:
                # служебные (action) и пустые сообщения пропускаем
                if getattr(m, "action", None) is not None or m.date == 0:
                    continue
                if limit and sent_now >= limit:
                    limit_hit = True
                    break

                dk = day_key(m.date)
                if dk != st["day"]:
                    if not flush():
                        return
                    run_ids = []
                    if not self.send_separator(dst_peer, day_label(m.date)):
                        return
                    st["day"] = dk

                hide = bool(HIDE_AUTHOR_FOR_MY_MESSAGES and m.out)
                if run_ids and hide != run_hide:
                    if not flush():
                        return
                    run_ids = []
                run_hide = hide
                run_ids.append(m.id)
                sent_now += 1

            if not flush():
                return
            if limit_hit:
                self.info("Тест готов: переслано %d. Проверь целевой чат." % sent_now)
                return
            st["last_id"] = max(st["last_id"], batch_max)
            self.info("Переслано: %d" % st["done"])
            time.sleep(PAUSE)

        self.info("Остановлено. Переслано: %d" % st["done"])

    def forward(self, src_peer, dst_peer, ids, hide_author):
        req = TLRPC.TL_messages_forwardMessages()
        req.from_peer = src_peer
        req.to_peer = dst_peer
        req.drop_author = hide_author
        for i in ids:
            req.id.add(Integer(i))
            req.random_id.add(Long(rnd()))
        resp, err = call(req)
        if err:
            if "FORWARDS_RESTRICTED" in err:
                self.info("В источнике запрещена пересылка (защищённый контент)")
            else:
                self.info("Ошибка пересылки: %s" % err)
            return False
        apply_updates(resp)
        time.sleep(PAUSE)
        return True

    def send_separator(self, dst_peer, text):
        req = TLRPC.TL_messages_sendMessage()
        req.peer = dst_peer
        req.message = text
        req.random_id = rnd()
        resp, err = call(req)
        if err:
            self.info("Ошибка отправки разделителя: %s" % err)
            return False
        apply_updates(resp)
        time.sleep(PAUSE)
        return True
