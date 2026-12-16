import json
import os
import random
import threading
import time
import traceback

from base_plugin import BasePlugin, MenuItemData, MenuItemType
from client_utils import get_messages_controller, send_request
from java.lang import Integer, Long
from org.telegram.tgnet import TLRPC
from typing import Any, List

from ui.bulletin import BulletinHelper
from ui.settings import Divider, Header, Input, Switch, Text

try:
    from android_utils import run_on_ui_thread
except Exception:  # pragma: no cover
    run_on_ui_thread = None

__id__ = "history_mover"
__name__ = "History Mover"
__description__ = "Пересылает историю чата в другой чат по порядку, с разделителями дат"
__author__ = "Leyzyy"
__version__ = "0.6.0"
__app_version__ = ">=12.5.1"
__sdk_version__ = ">=1.4.3.6"

# Свои сообщения пересылаются со скрытым автором (выглядят как обычные твои, их можно
# редактировать). Чужие пересылаются с подписью "Переслано от ...".
HIDE_AUTHOR_FOR_MY_MESSAGES = True
# Размер пачки (максимум Telegram за один запрос - 100)
BATCH = 100
# Сколько сообщений пересылать за один запрос (меньше - легче ответ при плохой сети)
FWD_CHUNK = 15
# Пауза между запросами, секунд
PAUSE = 1.0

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


LOG_BUF = []
LOG_LOCK = threading.Lock()
LOG_MAX_MEM = 400


def log_path():
    try:
        from org.telegram.messenger import ApplicationLoader
        d = str(ApplicationLoader.applicationContext.getFilesDir().getAbsolutePath())
    except Exception:
        import tempfile
        d = tempfile.gettempdir()
    return os.path.join(d, "history_mover.log")


def plog(msg):
    line = "%s %s" % (time.strftime("%d.%m %H:%M:%S"), msg)
    with LOG_LOCK:
        LOG_BUF.append(line)
        if len(LOG_BUF) > LOG_MAX_MEM:
            del LOG_BUF[:100]
        try:
            fp = log_path()
            if os.path.exists(fp) and os.path.getsize(fp) > 300000:
                with open(fp, "r", encoding="utf-8") as f:
                    keep = f.readlines()[-1000:]
                with open(fp, "w", encoding="utf-8") as f:
                    f.writelines(keep)
            with open(fp, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def read_log(n=0):
    try:
        with open(log_path(), "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception:
        lines = list(LOG_BUF)
    return lines[-n:] if n else lines


CONN_NAMES = {1: "ждёт сеть", 2: "подключается", 3: "подключено", 4: "подключается к прокси", 5: "обновляется"}


def conn_info():
    """Состояние соединения Telegram и прокси - главное для диагностики."""
    out = []
    try:
        from org.telegram.tgnet import ConnectionsManager
        from org.telegram.messenger import UserConfig
        st = int(ConnectionsManager.getInstance(UserConfig.selectedAccount).getConnectionState())
        out.append("связь=%s(%d)" % (CONN_NAMES.get(st, "?"), st))
    except Exception as e:
        out.append("связь=?(%s)" % e)
    try:
        from org.telegram.messenger import SharedConfig
        if SharedConfig.isProxyEnabled():
            pr = SharedConfig.currentProxy
            out.append("прокси=%s:%s" % (pr.address, pr.port))
        else:
            out.append("прокси=выкл")
    except Exception as e:
        out.append("прокси=?(%s)" % e)
    try:
        from org.telegram.messenger import ApplicationLoader
        out.append("сеть=%s" % ("есть" if ApplicationLoader.isNetworkOnline() else "НЕТ"))
    except Exception:
        pass
    return ", ".join(out)


ACT = {"t": 0.0, "note": ""}


def touch(note=""):
    ACT["t"] = time.time()
    ACT["note"] = note


def call(req, timeout=120, notify=None, alive=None, stats=None):
    """Синхронный вызов сырого запроса. Возвращает (ответ, текст_ошибки).
    alive() -> False прерывает ожидание (для принудительного перезапуска)."""
    timeouts = 0
    rname = type(req).__name__
    t0 = time.time()
    plog("-> %s | %s" % (rname, conn_info()))
    while True:
        ev = threading.Event()
        box = {}

        def cb(response, error):
            box["r"] = response
            box["e"] = error
            ev.set()

        touch("жду ответ Telegram")
        send_request(req, cb)
        waited = 0
        while not ev.wait(2):
            waited += 2
            if waited % 20 == 0:
                plog("   жду ответ %s уже %d сек | %s" % (rname, waited, conn_info()))
            if alive is not None and not alive():
                plog("   %s отменён (перезапуск)" % rname)
                return None, "CANCELLED"
            if waited >= timeout:
                break
        if not ev.is_set():
            # запрос мог дойти до сервера; повтор с теми же random_id безопасен (без дублей)
            timeouts += 1
            if stats is not None:
                stats["retries"] = timeouts
            plog("!! %s: нет ответа %d сек (попытка %d/4) | %s" % (rname, timeout, timeouts, conn_info()))
            if timeouts >= 4:
                return None, "TIMEOUT"
            if notify is not None:
                try:
                    notify("Нет ответа, повторяю (%d/3)" % timeouts)
                except Exception:
                    pass
            continue
        touch("ответ получен")
        err = box.get("e")
        if err is not None:
            text = str(getattr(err, "text", err))
            plog("<- %s ОШИБКА %s (%d мс)" % (rname, text, int((time.time() - t0) * 1000)))
            if text.startswith("FLOOD_WAIT_"):
                try:
                    wait = int(text.rsplit("_", 1)[1])
                except Exception:
                    wait = 30
                if stats is not None:
                    stats["flood"] = wait
                if notify is not None:
                    try:
                        notify("Лимит Telegram: жду %d сек" % wait)
                    except Exception:
                        pass
                end = time.time() + wait + 1
                while time.time() < end:
                    touch("лимит Telegram, осталось %d сек" % max(0, int(end - time.time())))
                    if alive is not None and not alive():
                        return None, "CANCELLED"
                    time.sleep(1)
                continue  # тот же random_id - повтор безопасен
            return None, text
        plog("<- %s ok (%d мс)" % (rname, int((time.time() - t0) * 1000)))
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
        st.pop("pending", None)
        st.pop("pending_sep", None)
        self.save_state()
        self.info("Продолжу после этого сообщения. Источник выбран. Теперь «Копирование: всё / продолжить» в меню чата")

    def on_plugin_load(self):
        self.source_id = None
        self.target_id = None
        self.stop_flag = False
        self.running = False
        self.last_msg = ""
        self.gen = 0
        self.auto_chunk = None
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
        if st and (st.get("pending") or st.get("pending_sep")):
            lines.append("Есть недосланная пачка - досылается первой, без дублей")
        if self.running and ACT["t"]:
            lines.append("Тишина: %d сек (%s)" % (int(time.time() - ACT["t"]), ACT["note"] or "-"))
        lines.append("Размер пачки сейчас: %d (%s)" % (self.chunk_size(), "авто" if self.get_setting("chunk_auto", True) else "вручную"))
        if self.last_msg:
            lines.append("Последнее событие: %s" % self.last_msg)
        return lines

    def on_show_status(self, view=None):
        self.resolve_target()
        text = "\n".join(self.status_lines())
        self.info(text)

    def log_subpage(self) -> List[Any]:
        lines = read_log(80)
        if not lines:
            return [Text(text="Лог пуст")]
        return [Header(text="Последние %d строк (новые внизу)" % len(lines))] + [Text(text=l) for l in lines]

    def on_copy_log(self, view=None):
        text = "\n".join(read_log(300))
        try:
            from org.telegram.messenger import AndroidUtilities
            AndroidUtilities.addToClipboard(text)
            self.info("Лог скопирован (%d строк). Вставь его мне в чат" % len(read_log(300)))
        except Exception as e:
            self.info("Не удалось скопировать: %s" % e)

    def on_clear_log(self, view=None):
        try:
            with LOG_LOCK:
                del LOG_BUF[:]
                open(log_path(), "w").close()
        except Exception:
            pass
        self.info("Лог очищен")

    def on_settings_start(self, view=None):
        self.start(0)

    def on_settings_force(self, view=None):
        self.start(0, force=True)

    def on_drop_pending(self, view=None):
        """Забыть недосланную пачку; следующий запуск берёт новые сообщения после last_id."""
        key = (self.source_id, self.target_id)
        st = self.progress.get(key)
        if not st:
            self.info("Нет прогресса для этой пары чатов")
            return
        had = bool(st.get("pending") or st.get("pending_sep"))
        if st.get("pending"):
            plog("ОТБРОШЕНА пачка: ids %s..%s (%d шт.)" % (st["pending"]["ids"][0], st["pending"]["ids"][-1], len(st["pending"]["ids"])))
        if st.get("pending_sep"):
            plog("ОТБРОШЕН разделитель: %s" % st["pending_sep"].get("text"))
        st.pop("pending", None)
        st.pop("pending_sep", None)
        self.save_state()
        self.info("Недосланная пачка сброшена" if had else "Недосланной пачки не было")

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
        items.append(Header(text="Размер пачки"))
        items.append(Switch(key="chunk_auto", text="Подбирать автоматически", default=True,
                            subtext="Растёт, пока ответы быстрые; падает при таймаутах и медленной сети"))
        items.append(Input(key="chunk_manual", text="Размер пачки (вручную / старт для авто)", default="15",
                           subtext="1-100 сообщений за один запрос"))
        items.append(Input(key="chunk_max", text="Максимум для авто", default="60",
                           subtext="Выше этого авто-режим не растёт"))
        items.append(Header(text="Диагностика"))
        items.append(Text(text="Связь сейчас: %s" % conn_info()))
        items.append(Text(text="Открыть лог", create_sub_fragment=self.log_subpage))
        items.append(Text(text="Скопировать лог", on_click=self.on_copy_log))
        items.append(Text(text="Очистить лог", on_click=self.on_clear_log))
        items.append(Header(text="Управление"))
        items.append(Text(text="Продолжить с последнего сообщения", accent=True, on_click=self.on_settings_start))
        items.append(Text(text="Перезапустить (если завис)", accent=True, on_click=self.on_settings_force))
        items.append(Text(text="Сбросить недосланную пачку", on_click=self.on_drop_pending))
        items.append(Text(text="Стоп", on_click=self.on_settings_stop))
        items.append(Text(text="Сбросить прогресс", red=True, on_click=self.on_settings_reset))
        return items

    # ---------- утилиты ----------
    def info(self, text):
        self.log(text)
        plog("ИНФО: %s" % text.replace("\n", " | "))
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
        plog("СТОП нажат")
        self.stop_flag = True
        self.info("Останавливаю после текущей пачки...")

    def on_reset(self, ctx):
        self.progress = {}
        self.save_state()
        self.info("Прогресс сброшен")

    def start(self, limit, force=False):
        if self.running and not force:
            idle = int(time.time() - ACT["t"]) if ACT["t"] else 0
            self.info("Копирование уже идёт (тишина %d сек: %s). Если завис - «Перезапустить» в настройках плагина" % (idle, ACT["note"] or "-"))
            return
        if not self.source_id or not self.target_id:
            self.info("Сначала выбери источник и цель (меню чата)")
            return
        if self.source_id == self.target_id:
            self.info("Источник и цель совпадают")
            return
        self.resolve_target()
        self.gen += 1  # старый (зависший) поток сам завершится
        gen = self.gen
        self.stop_flag = False
        self.running = True
        touch("запуск")
        plog("СТАРТ gen=%d limit=%d force=%s src=%s dst=%s | %s" % (gen, limit, force, self.source_id, self.target_id, conn_info()))
        threading.Thread(target=self.worker, args=(limit, gen), daemon=True).start()

    # ---------- основная работа ----------
    def worker(self, limit, gen):
        try:
            self.run(limit, gen)
        except Exception as e:
            plog("ИСКЛЮЧЕНИЕ: %s\n%s" % (e, traceback.format_exc()))
            if gen == self.gen:
                self.info("Ошибка: %s" % e)
        finally:
            if gen == self.gen:
                self.running = False
                touch("остановлено")

    def run(self, limit, gen):
        mc = get_messages_controller()
        src_peer = mc.getInputPeer(self.source_id)
        dst_peer = mc.getInputPeer(self.target_id)
        key = (self.source_id, self.target_id)
        st = self.progress.setdefault(key, {"last_id": 1, "day": None, "done": 0})
        alive = lambda: gen == self.gen
        sent_now = 0
        self.info("Старт. Уже переслано ранее: %d" % st["done"])

        # недоделанное с прошлого раза (с теми же random_id - дублей не будет)
        ps = st.get("pending_sep")
        if ps:
            if not self.send_separator(dst_peer, ps["text"], st, gen, ps["rid"], ps["day"]):
                return
        pf = st.get("pending")
        if pf:
            if not self.forward_chunked(src_peer, dst_peer, pf["ids"], pf["hide"], st, gen, pf["rids"]):
                return

        while not self.stop_flag and alive():
            req = TLRPC.TL_messages_getHistory()
            req.peer = src_peer
            req.offset_id = st["last_id"]
            req.offset_date = 0
            req.add_offset = -BATCH
            req.limit = BATCH
            req.max_id = 0
            req.min_id = 0
            req.hash = 0
            resp, err = call(req, notify=self.info, alive=alive)
            if err:
                if err != "CANCELLED":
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
                return self.forward_chunked(src_peer, dst_peer, list(run_ids), run_hide, st, gen)

            for m in batch:
                # служебные (action) и пустые сообщения пропускаем
                if getattr(m, "action", None) is not None or m.date == 0:
                    continue
                if limit and sent_now >= limit:
                    limit_hit = True
                    break

                dk = day_key(m.date)
                cur_day = tuple(st["day"]) if st["day"] else None
                if dk != cur_day:
                    if not flush():
                        return
                    run_ids = []
                    if not self.send_separator(dst_peer, day_label(m.date), st, gen, None, dk):
                        return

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
            touch("пауза")
            time.sleep(PAUSE)

        if alive():
            self.info("Остановлено. Переслано: %d" % st["done"])

    def _int_setting(self, key, default, lo=1, hi=100):
        try:
            v = int(str(self.get_setting(key, str(default))).strip())
        except Exception:
            v = default
        return max(lo, min(hi, v))

    def chunk_size(self):
        base = self._int_setting("chunk_manual", FWD_CHUNK)
        auto = self.get_setting("chunk_auto", True)
        if not auto:
            return base
        if self.auto_chunk is None:
            self.auto_chunk = base
        cap = self._int_setting("chunk_max", 60)
        self.auto_chunk = max(3, min(cap, self.auto_chunk))
        return self.auto_chunk

    def adapt_chunk(self, elapsed, stats):
        """Подбор размера пачки: быстро и без повторов - растим, медленно/повторы - уменьшаем."""
        if not self.get_setting("chunk_auto", True) or self.auto_chunk is None:
            return
        old = self.auto_chunk
        if stats.get("retries"):
            new = max(3, old // 2)
        elif stats.get("flood"):
            new = old  # лимит Telegram от размера пачки не зависит
        elif elapsed < 6:
            new = old + max(2, old // 4)
        elif elapsed > 20:
            new = max(3, old * 3 // 4)
        else:
            new = old
        cap = self._int_setting("chunk_max", 60)
        new = max(3, min(cap, new))
        if new != old:
            plog("размер пачки %d -> %d (ответ %.1f с, повторов %s)" % (old, new, elapsed, stats.get("retries", 0)))
        self.auto_chunk = new

    def forward_chunked(self, src_peer, dst_peer, ids, hide, st, gen, rids=None):
        """Пересылает порциями (размер подбирается); прогресс сохраняется после каждой."""
        rids = list(rids) if rids else [rnd() for _ in ids]
        k = 0
        while k < len(ids):
            size = self.chunk_size()
            c_ids = ids[k:k + size]
            c_rids = rids[k:k + size]
            stats = {}
            t0 = time.time()
            if not self.forward(src_peer, dst_peer, c_ids, hide, st, gen, c_rids, stats):
                if stats.get("retries") and self.auto_chunk:
                    self.auto_chunk = max(3, self.auto_chunk // 2)
                return False
            self.adapt_chunk(time.time() - t0, stats)
            st["last_id"] = max(st["last_id"], c_ids[-1])
            st["done"] += len(c_ids)
            self.save_state()
            k += len(c_ids)
        return True

    def forward(self, src_peer, dst_peer, ids, hide_author, st, gen, rids=None, stats=None):
        rids = rids or [rnd() for _ in ids]
        st["pending"] = {"ids": list(ids), "rids": list(rids), "hide": bool(hide_author)}
        self.save_state()
        req = TLRPC.TL_messages_forwardMessages()
        req.from_peer = src_peer
        req.to_peer = dst_peer
        req.drop_author = hide_author
        for i, r in zip(ids, rids):
            req.id.add(Integer(i))
            req.random_id.add(Long(r))
        resp, err = call(req, notify=self.info, alive=lambda: gen == self.gen, stats=stats)
        if err:
            if err == "CANCELLED":
                return False
            if "FORWARDS_RESTRICTED" in err:
                self.info("В источнике запрещена пересылка (защищённый контент)")
            else:
                self.info("Ошибка пересылки: %s" % err)
            return False
        apply_updates(resp)
        st.pop("pending", None)
        self.save_state()
        time.sleep(PAUSE)
        return True

    def send_separator(self, dst_peer, text, st, gen, rid, day):
        rid = rid or rnd()
        st["pending_sep"] = {"text": text, "rid": rid, "day": list(day) if day else None}
        self.save_state()
        req = TLRPC.TL_messages_sendMessage()
        req.peer = dst_peer
        req.message = text
        req.random_id = rid
        resp, err = call(req, notify=self.info, alive=lambda: gen == self.gen)
        if err:
            if err != "CANCELLED":
                self.info("Ошибка отправки разделителя: %s" % err)
            return False
        apply_updates(resp)
        st["day"] = tuple(day) if day else None
        st.pop("pending_sep", None)
        self.save_state()
        time.sleep(PAUSE)
        return True
