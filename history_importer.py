import random
import re
import threading
import time

from base_plugin import BasePlugin, MenuItemData, MenuItemType
from client_utils import get_messages_controller, send_request
from org.telegram.tgnet import NativeByteBuffer, TLRPC
from ui.bulletin import BulletinHelper

try:
    from android_utils import run_on_ui_thread
except Exception:  # pragma: no cover
    run_on_ui_thread = None

__id__ = "history_importer"
__name__ = "History Importer"
__description__ = "Переносит историю чата через официальный импорт Telegram вместе с медиа"
__author__ = "Leyzyy"
__version__ = "0.1.2"
__app_version__ = ">=12.5.1"
__sdk_version__ = ">=1.4.3.6"

LRM = "‎"
BATCH = 100
PAUSE = 1.0
PART_SIZE = 131072          # 128 КБ (524288 делится на это без остатка)
MAX_TXT_BYTES = 9 * 1024 * 1024
TEST_MEDIA = 3              # тест: берём историю с начала, пока не наберём столько медиа
TEST_MAX_MESSAGES = 300


# ---------------------------------------------------------------- утилиты API

def jlist(x):
    """Java-коллекции в плагинах не итерируются напрямую - читаем через size()/get()."""
    if x is None:
        return []
    try:
        return [x.get(i) for i in range(x.size())]
    except Exception:
        return list(x)

def rnd():
    return random.getrandbits(63)


def call(req, timeout=120):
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
                continue
            return None, text
        return box.get("r"), None


# ---------------------------------------------------------------- формат WhatsApp
def fmt_dt(ts):
    t = time.localtime(ts)
    return "%02d.%02d.%04d, %02d:%02d" % (t.tm_mday, t.tm_mon, t.tm_year, t.tm_hour, t.tm_min)


def ymd(ts):
    t = time.localtime(ts)
    return "%04d%02d%02d" % (t.tm_year, t.tm_mon, t.tm_mday)


def safe_name(s):
    return re.sub(r"[^A-Za-z0-9._-]", "_", s)


def clean_person(name):
    name = (name or "").replace(":", " ").replace("\n", " ").strip()
    return name or "Unknown"


def classify_document(doc):
    """Возвращает (тип, исходное_имя). Типы: video, voice, audio, doc, sticker."""
    kind = "doc"
    fname = None
    try:
        attrs = jlist(doc.attributes)
    except Exception:
        attrs = []
    for a in attrs:
        cn = str(a.getClass().getSimpleName())
        if "documentAttributeSticker" in cn:
            return "sticker", None
        if "documentAttributeVideo" in cn:
            kind = "video"
        elif "documentAttributeAnimated" in cn and kind == "doc":
            kind = "video"
        elif "documentAttributeAudio" in cn:
            kind = "voice" if getattr(a, "voice", False) else "audio"
        elif "documentAttributeFilename" in cn:
            fname = getattr(a, "file_name", None)
    return kind, fname


def input_media_for(m):
    """Строит InputMedia из существующего файла сообщения (без скачивания/загрузки)."""
    media = getattr(m, "media", None)
    if media is None:
        return None
    cn = str(media.getClass().getSimpleName())
    if "messageMediaPhoto" in cn and getattr(media, "photo", None) is not None:
        ph = media.photo
        if not getattr(ph, "access_hash", 0):
            return None
        ip = TLRPC.TL_inputPhoto()
        ip.id = ph.id
        ip.access_hash = ph.access_hash
        ip.file_reference = ph.file_reference if ph.file_reference is not None else bytes(0)
        im = TLRPC.TL_inputMediaPhoto()
        im.id = ip
        return "photo", None, im
    if "messageMediaDocument" in cn and getattr(media, "document", None) is not None:
        d = media.document
        if not getattr(d, "access_hash", 0):
            return None
        kind, fname = classify_document(d)
        if kind == "sticker":
            return None
        idoc = TLRPC.TL_inputDocument()
        idoc.id = d.id
        idoc.access_hash = d.access_hash
        idoc.file_reference = d.file_reference if d.file_reference is not None else bytes(0)
        im = TLRPC.TL_inputMediaDocument()
        im.id = idoc
        return kind, fname, im
    return None


class HistoryImporterPlugin(BasePlugin):
    def on_plugin_load(self):
        self.source_id = None
        self.target_id = None
        self.running = False
        self.stop_flag = False

        items = [
            ("hi_src", "Импорт: этот чат = источник", self.on_set_source),
            ("hi_dst", "Импорт: этот чат = цель", self.on_set_target),
            ("hi_test", "Импорт: тест (первые медиа)", self.on_test),
            ("hi_all", "Импорт: вся история", self.on_all),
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
        self.log("History Importer loaded")

    # ---------- UI ----------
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
        self.start(True)

    def on_all(self, ctx):
        self.start(False)

    def start(self, test):
        if self.running:
            self.info("Уже идёт")
            return
        if not self.source_id or not self.target_id:
            self.info("Сначала выбери источник и цель (меню чата)")
            return
        if self.source_id == self.target_id:
            self.info("Источник и цель совпадают")
            return
        self.running = True
        threading.Thread(target=self.worker, args=(test,), daemon=True).start()

    def worker(self, test):
        try:
            self.run(test)
        except Exception as e:
            self.info("Ошибка: %s" % e)
        finally:
            self.running = False

    # ---------- чтение истории ----------
    def collect(self, src_peer, test):
        """Читает историю с самого начала. Возвращает (lines, media_items)."""
        users = {}
        chats = {}
        lines = []
        medias = []  # (file_name, InputMedia)
        counter = 0
        last_id = 1
        total = 0
        while True:
            req = TLRPC.TL_messages_getHistory()
            req.peer = src_peer
            req.offset_id = last_id
            req.offset_date = 0
            req.add_offset = -BATCH
            req.limit = BATCH
            req.max_id = 0
            req.min_id = 0
            req.hash = 0
            resp, err = call(req)
            if err:
                raise RuntimeError("чтение истории: %s" % err)
            for u in jlist(resp.users):
                nm = " ".join(
                    p for p in (getattr(u, "first_name", None), getattr(u, "last_name", None)) if p
                )
                users[u.id] = nm or str(getattr(u, "username", "") or "")
            for c in jlist(resp.chats):
                chats[c.id] = getattr(c, "title", "") or ""
            batch = [m for m in jlist(resp.messages) if m.id > last_id]
            batch.sort(key=lambda x: x.id)
            if not batch:
                break
            for m in batch:
                last_id = max(last_id, m.id)
                if getattr(m, "action", None) is not None or m.date == 0:
                    continue
                total += 1
                fid = getattr(m, "from_id", None)
                uid = getattr(fid, "user_id", 0) if fid is not None else 0
                cid = getattr(fid, "channel_id", 0) if fid is not None else 0
                if uid:
                    who = users.get(uid, "User %s" % uid)
                elif cid:
                    who = chats.get(cid, "Chat")
                else:
                    who = "Unknown"
                who = clean_person(who)

                text = (getattr(m, "message", "") or "").strip("\n")
                im = None
                try:
                    im = input_media_for(m)
                except Exception as e:
                    self.log("media parse error id=%s: %s" % (m.id, e))

                head = "%s - %s: " % (fmt_dt(m.date), who)
                if im is not None:
                    kind, fname, inp = im
                    counter += 1
                    d = ymd(m.date)
                    if kind == "photo":
                        name = "IMG-%s-WA%04d.jpg" % (d, counter)
                    elif kind == "video":
                        name = "VID-%s-WA%04d.mp4" % (d, counter)
                    elif kind == "voice":
                        name = "PTT-%s-WA%04d.opus" % (d, counter)
                    elif kind == "audio":
                        name = "AUD-%s-WA%04d.mp3" % (d, counter)
                    else:
                        name = "DOC-%s-WA%04d-%s" % (d, counter, safe_name(fname or "file.bin"))
                    medias.append((name, inp))
                    body = "%s%s (file attached)" % (LRM, name)
                    if text:
                        body += "\n" + text
                    lines.append(head + body)
                elif text:
                    lines.append(head + text)
                else:
                    media = getattr(m, "media", None)
                    kind = str(media.getClass().getSimpleName()) if media is not None else "empty"
                    lines.append(head + "[%s]" % kind)

                if test and (len(medias) >= TEST_MEDIA or total >= TEST_MAX_MESSAGES):
                    return lines, medias
            self.info("Прочитано сообщений: %d, медиа: %d" % (total, len(medias)))
            time.sleep(0.3)
        return lines, medias

    # ---------- загрузка txt ----------
    def upload_text(self, data, file_name):
        file_id = rnd()
        parts = (len(data) + PART_SIZE - 1) // PART_SIZE
        for i in range(parts):
            chunk = data[i * PART_SIZE:(i + 1) * PART_SIZE]
            buf = NativeByteBuffer(len(chunk))
            buf.writeBytes(chunk)
            buf.rewind()
            req = TLRPC.TL_upload_saveFilePart()
            req.file_id = file_id
            req.file_part = i
            req.bytes = buf
            resp, err = call(req)
            if err:
                raise RuntimeError("загрузка txt, часть %d: %s" % (i, err))
        f = TLRPC.TL_inputFile()
        f.id = file_id
        f.parts = parts
        f.name = file_name
        f.md5_checksum = ""
        return f

    # ---------- обычную группу нужно превратить в супергруппу ----------
    def ensure_supergroup(self, dst_peer):
        """Импорт работает для личек и супергрупп. Обычную группу переводим в супергруппу."""
        cn = str(dst_peer.getClass().getSimpleName())
        if "inputPeerChat" not in cn:
            return dst_peer
        self.info("Целевая группа обычная, превращаю в супергруппу...")
        req = TLRPC.TL_messages_migrateChat()
        req.chat_id = dst_peer.chat_id
        resp, err = call(req)
        if err:
            raise RuntimeError("migrateChat: %s" % err)
        try:
            get_messages_controller().processUpdates(resp, False)
        except Exception:
            pass
        for c in jlist(getattr(resp, "chats", None)):
            n = str(c.getClass().getSimpleName())
            if "TL_channel" in n and "Forbidden" not in n and getattr(c, "access_hash", 0):
                p = TLRPC.TL_inputPeerChannel()
                p.channel_id = c.id
                p.access_hash = c.access_hash
                self.target_id = -c.id
                self.info("Группа стала супергруппой, дальше работаю с ней")
                return p
        raise RuntimeError("не нашёл новую супергруппу после migrateChat")

    # ---------- основной сценарий ----------
    def run(self, test):
        mc = get_messages_controller()
        src_peer = mc.getInputPeer(self.source_id)
        dst_peer = mc.getInputPeer(self.target_id)

        self.info("Читаю историю источника...")
        lines, medias = self.collect(src_peer, test)
        if not lines:
            self.info("В источнике нет сообщений")
            return
        text = "\n".join(lines) + "\n"
        data = text.encode("utf-8")
        if len(data) > MAX_TXT_BYTES:
            self.info("Текст истории слишком большой для одного импорта (%d МБ)" % (len(data) // 1048576))
            return
        self.info("Сообщений: %d, медиа: %d. Проверяю формат..." % (len(lines), len(medias)))

        dst_peer = self.ensure_supergroup(dst_peer)

        # 1. проверка формата
        chk = TLRPC.TL_messages_checkHistoryImport()
        chk.import_head = "\n".join(text.split("\n")[:100])
        r, err = call(chk)
        if err:
            self.info("Telegram не принял формат: %s" % err)
            return

        # 2. проверка цели
        cp = TLRPC.TL_messages_checkHistoryImportPeer()
        cp.peer = dst_peer
        r, err = call(cp)
        if err:
            self.info("Цель не подходит для импорта: %s" % err)
            return

        # 3. загрузка txt и старт импорта
        self.info("Загружаю текст истории...")
        f = self.upload_text(data, "WhatsApp Chat with Import.txt")
        init = TLRPC.TL_messages_initHistoryImport()
        init.peer = dst_peer
        init.file = f
        init.media_count = len(medias)
        r, err = call(init)
        if err:
            self.info("initHistoryImport: %s" % err)
            return
        import_id = r.id

        # 4. медиа
        for n, (name, inp) in enumerate(medias, 1):
            up = TLRPC.TL_messages_uploadImportedMedia()
            up.peer = dst_peer
            up.import_id = import_id
            up.file_name = name
            up.media = inp
            r2, err = call(up)
            if err:
                self.info("Медиа %s отклонено сервером: %s" % (name, err))
                return
            if n % 5 == 0 or n == len(medias):
                self.info("Медиа загружено: %d из %d" % (n, len(medias)))
            time.sleep(PAUSE)

        # 5. завершение
        fin = TLRPC.TL_messages_startHistoryImport()
        fin.peer = dst_peer
        fin.import_id = import_id
        r3, err = call(fin)
        if err:
            self.info("startHistoryImport: %s" % err)
            return
        self.info("Импорт запущен. Подожди пару минут и перезайди в целевой чат.")
