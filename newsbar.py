#!/usr/bin/env python3
import os, threading, urllib.request, urllib.parse, html, re, subprocess, shutil, webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gtk, Gdk, GLib

TOP_GAP = 40             # отстояние от горния ръб на екрана (px)
BOTTOM_GAP = 0           # отстояние от долния ръб на работната площ (px)
RIGHT_GAP = 8            # отстояние от десния ръб (px)
REFRESH_SECONDS = 15 * 60
MAX_ITEMS = 30
APP_TITLE = "Новини"
# тук се помни изборът "Винаги отгоре"
STATE_FILE = os.path.join(GLib.get_user_config_dir(), "newsbar.conf")

# (име, адрес, филтър по част от линка или None)
GENERAL = [
    ("Дневник", "https://www.dnevnik.bg/rss/", None),
    ("Blitz", "https://www.blitz.bg/rss", None),
    ("BBC", "http://feeds.bbci.co.uk/news/world/rss.xml", None),
    ("Lenta", "https://lenta.ru/rss/news", None),
]
TECH = [
    ("TechNews", "https://www.technews.bg/feed", None),
    ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index", None),
    ("The Verge", "https://www.theverge.com/rss/index.xml", None),
    ("Habr", "https://habr.com/ru/rss/news/?fl=ru", None),
]
GOSSIP_WORLD = [
    ("TMZ", "https://www.tmz.com/rss.xml", None),
    ("Page Six", "https://pagesix.com/feed/", None),
    ("Daily Mail", "https://www.dailymail.co.uk/tvshowbiz/index.rss", None),
]
GOSSIP_BG = [
    ("Дневник", "https://www.dnevnik.bg/rss/", "/razvlechenie/"),
]

# Местни новини: по една заявка към Google News за всяко населено място
LOCAL_TOWNS = ["Кресна", "Струмяни", "Микрево", "Илинденци",
               "Сандански", "Петрич", "Благоевград"]
BIG_CITIES = ["София", "Пловдив", "Варна", "Бургас"]
LOCAL_DAYS = 30          # колко дни назад да се търси
LOCAL_MAX_ITEMS = 60     # общо новини в "Местни новини"
BIG_CITY_ITEMS = 8       # най-много новини от всеки голям град


def gnews_url(town):
    q = urllib.parse.quote('"%s" when:%dd' % (town, LOCAL_DAYS))
    return ("https://news.google.com/rss/search?q=%s&hl=bg&gl=BG&ceid=BG:bg" % q)


LOCAL = [(t, gnews_url(t), None) for t in LOCAL_TOWNS]
BIG = [(t, gnews_url(t), None) for t in BIG_CITIES]

HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux) NewsBar/1.0"}


def local(tag):
    return tag.rsplit("}", 1)[-1]


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def clean(t):
    t = re.sub(r"<[^>]+>", "", t or "")
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def fetch_feed(spec, limit=12):
    name, url, flt = spec
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        data = urllib.request.urlopen(req, timeout=15).read()
        root = ET.fromstring(data)
    except Exception:
        return []
    out = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        title = link = date = outlet = None
        for ch in el:
            n = local(ch.tag)
            if n == "title" and title is None:
                title = clean(ch.text)
            elif n == "link" and link is None:
                href = ch.get("href")
                if href and ch.get("rel") in (None, "alternate"):
                    link = href
                elif ch.text and ch.text.strip():
                    link = ch.text.strip()
            elif n in ("pubDate", "published", "updated", "date") and date is None:
                date = parse_date(ch.text)
            elif n == "source" and outlet is None:      # Google News: името на изданието
                outlet = clean(ch.text)
        if not title or not link:
            continue
        if flt and flt not in link:
            continue
        src = name
        if outlet:
            suffix = " - " + outlet
            if title.endswith(suffix):
                title = title[:-len(suffix)].rstrip()
            src = "%s · %s" % (name, outlet)
        out.append({"title": title, "link": link, "dt": date, "src": src})
        if len(out) >= limit:
            break
    return out


def round_robin(lists):
    seen, res = set(), []
    idx = 0
    while any(idx < len(l) for l in lists):
        for l in lists:
            if idx < len(l):
                it = l[idx]
                if it["title"] not in seen:
                    seen.add(it["title"])
                    res.append(it)
        idx += 1
    return res


def fetch_many(specs, limit=12):
    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(lambda s: fetch_feed(s, limit), specs))


def build_plain(specs):
    return round_robin(fetch_many(specs))[:MAX_ITEMS]


def build_gossip():
    world = round_robin(fetch_many(GOSSIP_WORLD))
    bg = round_robin(fetch_many(GOSSIP_BG))
    res, w, b = [], 0, 0
    while (w < len(world) or b < len(bg)) and len(res) < MAX_ITEMS:
        for _ in range(4):          # 4 световни ...
            if w < len(world):
                res.append(world[w]); w += 1
        if b < len(bg):             # ... на 1 български
            res.append(bg[b]); b += 1
    return res[:MAX_ITEMS]


def by_date(items):
    floor = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(items, key=lambda i: i["dt"] or floor, reverse=True)


def build_local():
    # Google News не подрежда по дата, затова взимаме всичко и подреждаме сами.
    # Малките населени места и големите градове се редуват 1:1,
    # за да не изместят София и Пловдив местните новини.
    feeds = fetch_many(LOCAL + BIG, limit=100)
    small = by_date([it for lst in feeds[:len(LOCAL)] for it in lst])
    big = by_date([it for lst in feeds[len(LOCAL):]
                   for it in by_date(lst)[:BIG_CITY_ITEMS]])
    return round_robin([small, big])[:LOCAL_MAX_ITEMS]


def load_above():
    try:
        with open(STATE_FILE) as f:
            return f.read().strip() == "above=1"
    except OSError:
        return False


def save_above(value):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w") as f:
            f.write("above=%d\n" % value)
    except OSError:
        pass


def open_in_firefox(url):
    ff = shutil.which("firefox") or "firefox"
    try:
        subprocess.Popen([ff, "--new-tab", url], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        webbrowser.open_new_tab(url)


CSS = b"""
window { background: #161b22; }
label { color: #c9d1d9; font-size: 10pt; }
label.title { color: #e6edf3; font-size: 10pt; }
label.meta { color: #8b949e; font-size: 8pt; }
.row { padding: 6px 10px; border-bottom: 1px solid #21262d; }
eventbox { background: #161b22; }
eventbox:hover { background: #222b38; }
checkbutton { padding: 4px 10px; }
"""


def fmt_time(dt):
    if not dt:
        return ""
    d = dt.astimezone()
    if d.date() == datetime.now().astimezone().date():
        return d.strftime("%H:%M")
    return d.strftime("%d.%m %H:%M")


class Panel(Gtk.Box):
    def __init__(self, title, color):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        hdr = Gtk.Label(label=title.upper(), xalign=0)
        css = ("label { background: %s; color: #ffffff; font-weight: bold;"
               " font-size: 11pt; padding: 8px 10px;"
               " border-bottom: 3px solid rgba(0,0,0,0.35); }" % color)
        prov = Gtk.CssProvider()
        prov.load_from_data(css.encode())
        hdr.get_style_context().add_provider(
            prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.pack_start(hdr, False, False, 0)
        self.sw = Gtk.ScrolledWindow()
        self.sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.sw.set_min_content_height(50)
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.sw.add(self.box)
        self.pack_start(self.sw, True, True, 0)
        self.set_items(None)

    def _clear(self):
        for c in self.box.get_children():
            self.box.remove(c)

    def set_items(self, items):
        self._clear()
        if items is None or not items:
            txt = "Зареждане…" if items is None else "Няма новини (проверка на връзката)"
            lab = Gtk.Label(label=txt, xalign=0)
            lab.get_style_context().add_class("row")
            self.box.pack_start(lab, False, False, 0)
        for it in items or []:
            ev = Gtk.EventBox()
            ev.connect("button-press-event", self.on_click, it["link"])
            ev.connect("enter-notify-event", self.on_enter)
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            row.get_style_context().add_class("row")
            t = Gtk.Label(label=it["title"], xalign=0)
            t.get_style_context().add_class("title")
            t.set_line_wrap(True)
            t.set_line_wrap_mode(2)   # WORD_CHAR
            t.set_max_width_chars(34)
            m = Gtk.Label(label="%s  %s" % (it["src"], fmt_time(it["dt"])), xalign=0)
            m.get_style_context().add_class("meta")
            m.set_line_wrap(True)
            m.set_max_width_chars(40)
            row.pack_start(t, False, False, 0)
            row.pack_start(m, False, False, 0)
            ev.add(row)
            self.box.pack_start(ev, False, False, 0)
        self.box.show_all()
        return False

    def on_click(self, widget, event, url):
        if event.button in (1, 2):      # ляв или среден бутон
            open_in_firefox(url)
        return True

    def on_enter(self, widget, event):
        w = widget.get_window()
        if w:
            w.set_cursor(Gdk.Cursor.new_from_name(widget.get_display(), "pointer"))


def main():
    prov = Gtk.CssProvider()
    prov.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    display = Gdk.Display.get_default()
    mon = display.get_primary_monitor() or display.get_monitor(0)
    wa = mon.get_workarea()          # без панела на Cinnamon
    geo = mon.get_geometry()         # целият екран
    W = wa.width // 6                # обща ширина, заедно с рамката
    top = max(geo.y + TOP_GAP, wa.y)
    H = wa.y + wa.height - BOTTOM_GAP - top   # височина, заедно със заглавната лента

    win = Gtk.Window(title=APP_TITLE)    # стандартна системна заглавна лента
    win.set_default_size(W, H)
    win.stick()
    win.connect("destroy", Gtk.main_quit)

    check = Gtk.CheckButton(label="Винаги отгоре")
    check.set_active(load_above())

    def on_toggled(button):
        win.set_keep_above(button.get_active())
        save_above(button.get_active())

    def on_state(widget, event):
        # ако опцията се смени от менюто на заглавната лента, отметката я следва
        if event.changed_mask & Gdk.WindowState.ABOVE:
            check.set_active(bool(event.new_window_state & Gdk.WindowState.ABOVE))
        return False

    check.connect("toggled", on_toggled)
    win.connect("window-state-event", on_state)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, homogeneous=True)
    p_gen = Panel("Общи новини", "#1f6feb")
    p_tech = Panel("Технологии и ИТ", "#238636")
    p_gos = Panel("Звезди и клюки", "#bf3989")
    p_loc = Panel("Местни новини", "#c2410c")
    for p in (p_gen, p_loc, p_tech, p_gos):
        root.pack_start(p, True, True, 0)
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    outer.pack_start(check, False, False, 0)
    outer.pack_start(root, True, True, 0)
    win.add(outer)
    win.set_keep_above(check.get_active())
    win.show_all()

    def place():
        # горе на TOP_GAP, вдясно, отчитайки реалната ширина на рамката
        gw = win.get_window()
        if gw:
            fe = gw.get_frame_extents()
            win.move(wa.x + wa.width - fe.width - RIGHT_GAP, top)
        return False

    def fit():
        # коригира размера, като отчита рамката на системната лента
        gw = win.get_window()
        if gw:
            fe = gw.get_frame_extents()
            extra_h = fe.height - win.get_allocated_height()
            extra_w = fe.width - win.get_allocated_width()
            win.resize(W - extra_w, H - extra_h)
            GLib.timeout_add(300, place)
        return False

    win.move(wa.x + wa.width - W - RIGHT_GAP, top)
    GLib.timeout_add(400, fit)

    jobs = ((p_gen, lambda: build_plain(GENERAL)),
            (p_tech, lambda: build_plain(TECH)),
            (p_gos, build_gossip),
            (p_loc, build_local))

    def worker(panel, fn):
        GLib.idle_add(panel.set_items, fn())

    def refresh():
        for panel, fn in jobs:          # всяка секция се зарежда паралелно
            threading.Thread(target=worker, args=(panel, fn), daemon=True).start()
        return True

    refresh()
    GLib.timeout_add_seconds(REFRESH_SECONDS, refresh)
    Gtk.main()


if __name__ == "__main__":
    main()
