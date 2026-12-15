import json
import os
import random
import threading
import time

from base_plugin import BasePlugin, MenuItemData, MenuItemType
from client_utils import get_messages_controller, send_request
from java.lang import Integer, Long
from org.telegram.tgnet import TLRPC
from typing import Any, List

from ui.bulletin import BulletinHelper
from ui.settings import Divider, Header, Text

try:
    from android_utils import run_on_ui_thread
except Exception:  # pragma: no cover
    run_on_ui_thread = None

__id__ = "history_mover"
__name__ = "History Mover"
__description__ = "Пересылает историю чата в другой чат по порядку, с разделителями дат"
__author__ = "Leyzyy"
__version__ = "0.3.0"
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


def call(req, timeout=90, notify=None):
    """Синхронный вызов сырого запроса. Возвращает (ответ, текст_ошибки)."""
    timeouts = 0
    while True:
        ev = threading.Event()
        box = {}

        def cb(response, error):
            box["r"] = response
            box["e"] = error
            ev.set()

        send_request(req, cb)
        if not ev.wait(timeout):
            # запрос мог дойти до сервера; повтор с теми же random_id безопасен (без дублей)
            timeouts += 1
            if timeouts >= 4:
                return None, "TIMEOUT"
            if notify is not None:
                try:
                    notify("Нет ответа, повторяю (%d/3)" % timeouts)
                except Exception:
                    pass
            continue
        err = box.get("e")
        if err is not None:
            text = str(getattr(err, "text", err))
            if text.startswith("FLOOD_WAIT_"):
                try:
                    wait = int(text.rsplit("_", 1)[1])
                except Exception:
                    wait = 30
                if notify is not None:
                    try:
                        notify("Лимит Telegram: жду %d сек" % wait)
                    except Exception:
                        pass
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


def state_path():
    try:
        from org.telegram.messenger import ApplicationLoader
        d = str(ApplicationLoader.applicationContext.getFilesDir().getAbsolutePath())
    except Exception:
        import tempfile
        d = tempfile.gettempdir()
    return os.path.join(d, "history_mover_state.json")


class HistoryMoverPlugin(BasePlugin):
    def load_state(self):
        try:
            with open(state_path(), "r", encoding="utf-8") as f:
                raw = json.load(f)
            if "progress" in raw:
                self.source_id = raw.get("source") or self.source_id
                self.target_id = raw.get("target") or self.target_id
                self.last_msg = raw.get("last_msg") or ""
                raw = raw["progress"]
            out = {}
            for k, v in raw.items():
                a, b = k.split("|")
                out[(int(a), int(b))] = v
            return out
        except Exception:
            return {}

    def save_state(self):
        try:
            raw = {
                "progress": {"%d|%d" % k: v for k, v in self.progress.items()},
                "source": self.source_id,
                "target": self.target_id,
                "last_msg": self.last_msg,
            }
            with open(state_path(), "w", encoding="utf-8") as f:
                json.dump(raw, f)
        except Exception as e:
            self.log("save_state error: %s" % e)

    def resolve_target(self):
        """Если целевая группа стала супергруппой - её id поменялся. Переносим цель и прогресс."""
        try:
            mc = get_messages_controller()
            if self.target_id and self.target_id < 0:
                chat = mc.getChat(Long(-self.target_id))
                mig = getattr(chat, "migrated_to", None) if chat is not None else None
                if mig is not None:
                    new_id = -int(mig.channel_id)
                    old = (self.source_id, self.target_id)
                    if old in self.progress and (self.source_id, new_id) not in self.progress:
                        self.progress[(self.source_id, new_id)] = self.progress.pop(old)
                    self.target_id = new_id
                    self.save_state()
                    self.info("Цель стала супергруппой, переключился на новый id")
                    return
                ch = mc.getChat(Long(-self.target_id))
                mf = getattr(ch, "migrated_from_chat_id", 0) if ch is not None else 0
                if mf:
                    old = (self.source_id, -int(mf))
                    if old in self.progress and (self.source_id, self.target_id) not in self.progress:
                        self.progress[(self.source_id, self.target_id)] = self.progress.pop(old)
                        self.save_state()
        except Exception as e:
            self.log("resolve_target error: %s" % e)

    def on_resume_after(self, ctx):
        """Контекстное меню сообщения: считать его последним уже скопированным."""
        try:
            msg = ctx.get("message")
            mid = int(msg.getId())
            date = int(msg.messageOwner.date)
            did = int(msg.getDialogId())
        except Exception as e:
            self.info("Не удалось прочитать сообщение: %s" % e)
            return
        if not self.target_id:
            self.info("Сначала выбери цель: открой новую группу -> меню -> «Копирование: этот чат = цель»")
            return
        self.source_id = did
        self.resolve_target()
        key = (self.source_id, self.target_id)
        st = self.progress.setdefault(key, {"last_id": 1, "day": None, "done": 0})
        st["last_id"] = mid
        st["day"] = day_key(date)
        self.save_state()
        self.info("Продолжу после этого сообщения. Источник выбран. Теперь «Копирование: всё / продолжить» в меню чата")

    def on_plugin_load(self):
        self.source_id = None
        self.target_id = None
        self.stop_flag = False
        self.running = False
        self.last_msg = ""
        self.progress = self.load_state()

        self.add_menu_item(
            MenuItemData(
                menu_type=MenuItemType.MESSAGE_CONTEXT_MENU,
                item_id="hm_resume",
                text="Копирование: продолжить после этого сообщения",
                on_click=self.on_resume_after,
            )
        )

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

    # ---------- настройки плагина ----------
    def status_lines(self):
        key = (self.source_id, self.target_id)
        st = self.progress.get(key)
        lines = [
            "Состояние: %s" % ("копирование идёт" if self.running else "не запущено"),
            "Источник: %s" % (self.source_id or "не выбран"),
            "Цель: %s" % (self.target_id or "не выбрана"),
        ]
        if st:
            lines.append("Переслано сообщений: %d" % st.get("done", 0))
            lines.append("Последнее id в источнике: %s" % st.get("last_id"))
            d = st.get("day")
            if d:
                lines.append("Текущая дата: день %d года %d" % (d[1], d[0]))
        else:
            lines.append("Прогресса для этой пары чатов нет")
        if self.last_msg:
            lines.append("Последнее событие: %s" % self.last_msg)
        return lines

    def on_show_status(self, view=None):
        self.resolve_target()
        text = "\n".join(self.status_lines())
        self.info(text)

    def on_settings_start(self, view=None):
        self.start(0)

    def on_settings_stop(self, view=None):
        self.on_stop(None)

    def on_settings_reset(self, view=None):
        self.on_reset(None)

    def create_settings(self) -> List[Any]:
        items = [Header(text="Статус (на момент открытия)")]
        for line in self.status_lines():
            items.append(Text(text=line))
        items.append(Text(text="Показать статус сейчас", on_click=self.on_show_status))
        items.append(Divider(text="Чаты выбираются в меню чата: источник и цель"))
        items.append(Header(text="Управление"))
        items.append(Text(text="Продолжить с последнего сообщения", accent=True, on_click=self.on_settings_start))
        items.append(Text(text="Стоп", on_click=self.on_settings_stop))
        items.append(Text(text="Сбросить прогресс", red=True, on_click=self.on_settings_reset))
        return items

    # ---------- утилиты ----------
    def info(self, text):
        self.log(text)
        self.last_msg = "%s %s" % (time.strftime("%H:%M:%S"), text)
        try:
            self.save_state()
        except Exception:
            pass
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
            self.save_state()
            self.info("Источник выбран: %s" % did)

    def on_set_target(self, ctx):
        did = self.dialog_id(ctx)
        if did:
            self.target_id = did
            self.save_state()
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
        self.save_state()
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
        self.resolve_target()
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
                    self.save_state()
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
            self.save_state()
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
        resp, err = call(req, notify=self.info)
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
        resp, err = call(req, notify=self.info)
        if err:
            self.info("Ошибка отправки разделителя: %s" % err)
            return False
        apply_updates(resp)
        time.sleep(PAUSE)
        return True
