#!/usr/bin/env python3
"""Web page and daily schedule around the grocy-* scripts, as a Home Assistant app.

The scripts in bin/ do the actual work and are the same files as the command-line tools.
Home Assistant shows the page through ingress, which also takes care of signing in.

For trying it outside Home Assistant: HOME=/some/dir python3 server.py --dev
(reads $HOME/options.json and listens on 127.0.0.1:8099).
"""
import datetime as dt
import hashlib
import http.server
import io
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

DEV = "--dev" in sys.argv
APP = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path.home()
PORT = 8099
BUSY = ("reading", "matching", "adding")  # receipt states that end by themselves
SETTLED = ("ready", "added", "products")  # receipt states in which it can be changed
SEEN_WAIT = 10  # seconds an open page has to show a result before it becomes a notification
INGRESS = "172.30.32.2"  # the only address Home Assistant's ingress calls from
MAX_UPLOAD = 20 * 1024 * 1024

OPTIONS = json.loads((DATA / "options.json").read_text())
CONFIG = DATA / ".config/grocy-prices/config.ini"
GLYPHS = DATA / ".local/share/rimi-receipt/glyphs.json"
STATE = DATA / ".local/state/grocy-prices"
RECEIPTS = DATA / "receipts"


def prepare():
    """Put settings and known characters where the scripts look for them."""
    for d in (CONFIG.parent, GLYPHS.parent, STATE, RECEIPTS):
        d.mkdir(parents=True, exist_ok=True)
    CONFIG.touch(mode=0o600)
    CONFIG.write_text(f"[grocy]\nurl = {OPTIONS['grocy_url'].rstrip('/')}\n"
                      f"api_key = {(OPTIONS.get('grocy_api_key') or '').strip().replace('%', '%%')}\n")
    known = json.loads((APP / "glyphs.json").read_text())
    if GLYPHS.exists():
        known.update(json.loads(GLYPHS.read_text()))  # characters taught here win
    GLYPHS.write_text(json.dumps(known, ensure_ascii=False, indent=0, sort_keys=True) + "\n")


prepare()
sys.path.insert(0, str(APP / "bin"))


def load(name):
    key = name.replace("-", "_")
    loader = importlib.machinery.SourceFileLoader(key, str(APP / "bin" / name))
    sys.modules[key] = mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(key, loader))
    loader.exec_module(mod)
    return mod


shops = load("grocy-prices")
reader = load("rimi-receipt")
importer = load("grocy-receipt")

grocy = shops.Grocy(OPTIONS["grocy_url"], (OPTIONS.get("grocy_api_key") or "").strip())
choices = importer.Choices()
NET = shops.NET_ERRORS


class UserError(Exception):
    """Something to tell the person at the screen."""


def explain(e):
    if isinstance(e, UserError):
        return str(e)
    if isinstance(e, urllib.error.HTTPError):
        if e.code == 401:
            return "Grocy refused the API key. Check it in this app's configuration."
        return importer.api_error(e)
    if isinstance(e, NET):
        return f"No connection: {importer.api_error(e)}"
    return f"{type(e).__name__}: {e}"


def log(*a):
    print(dt.datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# --- background work ---------------------------------------------------------

jobs = queue.Queue()


def worker():
    while True:
        func, args = jobs.get()
        try:
            func(*args)
        except Exception:
            traceback.print_exc()


# --- receipts ----------------------------------------------------------------

class Receipt:
    """An uploaded PDF and where it is on its way into Grocy.

    status: reading, unknown (characters to teach), failed, matching, ready, adding, added,
    products (the products are saved, but nothing is added to the stock)"""

    all = {}
    lock = threading.RLock()

    def __init__(self, rid):
        self.id, self.rec, self.lines, self.unknown = rid, None, None, []
        self.status, self.message, self.progress = "reading", "", ""
        self.left = []  # items left out this time; None = whatever an older version didn't add
        self.due = {}  # due dates set by hand
        self.only = False  # the person chose to save the products without stock
        self.told = False  # whether the latest result was seen on the page or sent as a notification
        self.seen = self.finished = 0.0
        self.lock = threading.RLock()
        self.pdf, self.meta = RECEIPTS / f"{rid}.pdf", RECEIPTS / f"{rid}.json"

    @property
    def note(self):
        return f"Rimi {self.rec['date'][:10]} receipt {self.rec['receipt_no']}"

    @property
    def bought(self):
        return self.rec["date"][:10]

    def save(self):
        if self.lines is not None:
            self.left = [self.key(x) for x in self.lines if x.skip == "this time"]
            self.due = {self.key(x): x.due for x in self.lines if x.due}
        tmp = self.meta.with_suffix(".tmp")
        tmp.write_text(json.dumps({"rec": self.rec, "left": self.left, "due": self.due, "added": self.status == "added",
                                   "products": self.status == "products", "only": self.only, "told": self.told},
                                  ensure_ascii=False, default=str))
        tmp.replace(self.meta)

    @staticmethod
    def key(line):
        return f"{importer.norm(line.name)} {line.unit}"

    def set(self, status, message=""):
        self.status, self.message, self.progress = status, message, ""

    # notifications
    def finish(self, work, *args):
        """Do a piece of work, then tell how it went unless the page has shown it by then."""
        work(*args)
        if self.told or self.status in BUSY:
            return
        self.finished = time.monotonic()
        timer = threading.Timer(SEEN_WAIT, self.announce, (self.finished,))
        timer.daemon = True
        timer.start()

    def announce(self, finished):
        with self.lock:
            if self.told or self.finished != finished or self.status in BUSY or Receipt.all.get(self.id) is not self:
                return
            self.told = True
            self.save()
            news = None if self.seen >= finished else self.news()
        if news:
            tell(*news, tag=f"grocy-shopping-{self.id}")

    def news(self):
        """(title, text) about where the receipt is now"""
        about = ""
        if self.rec:
            day = dt.datetime.fromisoformat(self.rec["date"])
            about = f"{day.day} {day:%B}, €{float(self.rec['total']):.2f}: "
        if self.status == "unknown":
            return "Receipt needs a letter", "It has a character that hasn't been seen before. Open Shopping to say which one it is."
        if self.status == "failed":
            return "Problem with a receipt", about + self.message
        left, done = importer.todo(self.lines), sum(x.done for x in self.lines)
        if self.status == "products":
            return "Products saved", f"{about}{len(left)} item{'s' if len(left) != 1 else ''}, nothing added to the stock."
        if self.message and self.only:
            return "Products only partly saved", about + self.message
        if self.message:
            return "Receipt only partly added", f"{about}{done} of {done + len(left)} items are in Grocy. {self.message}"
        if self.status == "added":
            return "Receipt added to Grocy", f"{about}{done} item{'s' if done != 1 else ''} in Grocy."
        if not left:
            return "Receipt ready to review", about + "nothing to add, every item is left out."
        new = sum(bool(x.new) for x in left)
        return "Receipt ready to review", (f"{about}{len(left)} item{'s' if len(left) != 1 else ''} to add"
                                           + (f", {new} new to Grocy." if new else "."))

    # reading the picture
    def read(self):
        try:
            glyphs = reader.load_glyphs()
            rows = reader.read_lines(reader.load_picture(self.pdf), glyphs)
            self.unknown = []
            for y, text, cells in rows:
                for col, cell in cells:
                    self.unknown.append({"text": text, "col": col, "y": y, "cell": cell})
            rec = reader.parse([t for _, t, _ in rows])
            if not rec["receipt_no"]:
                rec["problems"].append("no receipt number found")
        except reader.ReceiptError as e:
            return self.set("failed", str(e))
        except Exception as e:
            traceback.print_exc()
            return self.set("failed", explain(e))
        names = "\n".join(i["name"] for i in rec["items"])
        if reader.UNKNOWN in names or (self.unknown and rec["problems"]):
            return self.set("unknown")
        self.unknown = []  # only in the card payment details, which aren't used
        if rec["problems"]:
            return self.set("failed", "The receipt couldn't be read reliably: " + "; ".join(rec["problems"]))
        with Receipt.lock:
            twin = next((r for r in Receipt.all.values() if r is not self and r.rec
                         and (r.rec["receipt_no"], r.rec["date"]) == (rec["receipt_no"], rec["date"])), None)
            if twin:
                return self.set("failed", "This receipt is already in the list.")
            self.rec = rec
        self.save()
        self.match()

    # finding the products
    def match(self):
        self.set("matching")
        try:
            st = importer.Stock(grocy)
            free = {v["class"] for v in self.rec["vat"] if float(v["rate"]) == 0}
            lines = {}
            for item in self.rec["items"]:
                key = (importer.norm(item["name"]), item["unit"])
                if key in lines:
                    lines[key].qty += float(item["quantity"])
                    lines[key].total += float(item["total"])
                else:
                    lines[key] = importer.Line(item)
                    lines[key].vat_free = item["vat"] in free
            lines = list(lines.values())
            for n, line in enumerate(lines, 1):
                self.progress = f"{n} of {len(lines)}"
                importer.resolve(line, st, choices)
            importer.mark_done(lines, st, self.note)
            for x in lines:
                x.due = self.due.get(self.key(x))
                if not x.skip and not x.done and (self.left is None or self.key(x) in self.left):
                    x.skip = "this time"
        except Exception as e:
            if not isinstance(e, NET):
                traceback.print_exc()
            return self.set("failed", explain(e))
        with self.lock:
            self.lines = lines
            self.settle()

    def settle(self):
        """ready, added or products, from what is left to do"""
        left = importer.todo(self.lines)
        status = ("added" if not left and any(x.done for x in self.lines)
                  else "products" if self.only and left and all(x.pid and not x.new for x in left) else "ready")
        if self.status != status:
            self.set(status)
            self.save()

    def refresh(self):
        """Current stock; also notices products that another receipt has created meanwhile."""
        st = importer.Stock(grocy)
        for x in self.lines:
            if x.new:
                link = re.search(r"/p/(\d+)", x.new["link"] or "")
                pid = (choices.get(x.name).get("product_id") or st.by_name.get(importer.norm(x.new["name"]))
                       or (link and st.by_rimi.get(link[1])))
                if pid in st.products and str(st.products[pid].get("active", 1)) == "1":
                    x.pid, x.new = pid, None
                    x.per_piece = choices.get(x.name).get("per_piece") or x.per_piece
            elif x.pid and x.pid not in st.products:  # deleted in Grocy
                x.pid = None
                if not x.skip:
                    importer.identify(x, st)
        importer.mark_done(self.lines, st, self.note)
        return st

    def view(self):
        if self.status == "adding":  # holds the lock until it's done
            return self.summary()
        with self.lock:
            if self.status in SETTLED and self.lines is not None:
                st = self.refresh()
                self.settle()
                entries = st.entries(self.note) if any(x.done for x in self.lines) else []
                return {**self.summary(), "lines": [self.line_view(i, x, st, entries) for i, x in enumerate(self.lines)],
                        "stock": [self.entry_view(e, st) for e in entries],
                        "groups": st.groups, "locations": st.locations, "units": st.units}
            out = self.summary()
            if self.status == "unknown":
                u = self.unknown[0]
                out["teach"] = {"text": u["text"], "col": u["col"], "y": int(u["y"]), "left": len(self.unknown)}
            return out

    def summary(self):
        r = self.rec or {}
        return {"id": self.id, "status": self.status, "message": self.message, "progress": self.progress,
                "store": r.get("store"), "date": r.get("date"), "receipt_no": r.get("receipt_no"),
                "total": r.get("total") and float(r["total"])}

    @staticmethod
    def entry_view(e, st):
        """Something in stock. Grocy splits a purchase when part of it is opened, so there can be more than one."""
        p, due = st.products.get(int(e["product_id"]), {}), e["best_before_date"]
        return {"id": int(e["id"]), "name": p.get("name", "?"), "amount": float(e["amount"]),
                "unit": p and int(p["qu_id_stock"]), "due": None if due == importer.NEVER else due,
                "open": str(e["open"]) == "1"}

    def line_view(self, i, x, st, entries):
        out = {"i": i, "receipt_name": x.name, "qty": x.qty, "qty_unit": x.unit, "total": round(x.total, 2),
               "skip": x.skip, "done": x.done, "new": bool(x.new)}
        p = x.new or st.products.get(x.pid)
        if p:
            amount = x.amount(st)
            group, location = (p["group"], p["location"]) if x.new else (p["product_group_id"], p["location_id"])
            out.update(name=p["name"], group=group and int(group), location=location and int(location),
                       amount=amount, unit=p["unit"] if x.new else int(p["qu_id_stock"]),
                       price=round(x.total / amount, 4) if amount else None)
            if x.done:
                due = min((e["best_before_date"] or importer.NEVER for e in entries if int(e["product_id"]) == x.pid),
                          default=importer.NEVER)
                out.update(due=None if due == importer.NEVER else due)
            else:
                due = importer.due_date(x, st, self.bought)
                out.update(due=None if due == importer.NEVER else due, due_set=bool(x.due))
            if x.new:
                out.update(guess=p["guess"], link=p["link"],
                           about=shops.describe(x.facts(st)[0], p["nutrition"]))
        return out

    # changes from the page
    def change(self, i, body):
        with self.lock:
            if self.status not in SETTLED or self.lines is None:
                raise UserError("This receipt is busy, try again in a moment.")
            x, do = self.lines[i], body.get("do")
            if x.done:
                raise UserError("That one is already in Grocy.")
            st = importer.Stock(grocy)
            if do == "skip":
                x.skip = "this time"
            elif do == "never":
                x.skip = "never import"
                choices.set(x.name, skip=True)
            elif do == "restore":
                x.skip = None
                if choices.get(x.name).get("skip"):
                    choices.set(x.name)
                if not x.pid and not x.new:
                    importer.identify(x, st)
            elif do == "match":
                pid = int(body["product"])
                if pid not in st.products:
                    raise UserError("That product isn't in Grocy any more.")
                x.pid, x.new, x.skip, x.override, x.per_piece = pid, None, None, None, None
                if self.only:  # otherwise remembered when it's added
                    choices.set(x.name, product_id=pid)
            elif do == "new":
                x.pid = x.new = x.skip = x.override = x.per_piece = None
                importer.identify(x, st)
                if x.pid:
                    raise UserError(f"Grocy already has this product: {st.products[x.pid]['name']}")
            elif do == "amount":
                amount = float(body["amount"])
                if not 0 < amount < 1e6:
                    raise UserError("The amount must be more than 0.")
                if x.unit in importer.SIZES:
                    x.override = amount
                else:
                    x.per_piece = amount / x.qty
            elif do == "edit" and x.new:
                name = re.sub(r"\s+", " ", str(body["name"])).strip()
                if not name:
                    raise UserError("The product needs a name.")
                if importer.norm(name) in {importer.norm(p["name"]) for p in st.products.values()}:
                    raise UserError("Grocy already has a product with that name. Match to it instead.")
                unit = int(body["unit"])
                if unit not in st.units or int(body["location"]) not in st.locations:
                    raise UserError("That unit or location isn't in Grocy any more.")
                if unit != x.new["unit"]:
                    x.override = x.per_piece = None
                x.new.update(name=name, unit=unit, location=int(body["location"]),
                             group=int(body["group"]) if body.get("group") else None, guess=False)
            else:
                raise UserError("Unknown action.")
            self.save()

    def set_due(self, dates, stock):
        """dates: {line number: ISO date, or "" for no due date}; stock: the same by stock entry, for what is in Grocy"""
        with self.lock:
            if self.status not in SETTLED or self.lines is None:
                raise UserError("This receipt is busy, try again in a moment.")
            new, edits = {}, []
            if stock:
                st = importer.Stock(grocy)
                entries = {int(e["id"]): e for e in st.entries(self.note)}
                for i, date in stock.items():
                    if not (e := entries.get(int(i))):
                        raise UserError("Something on this list was used or changed in Grocy meanwhile. Cancel and open the due dates again.")
                    try:
                        edits.append((e, importer.parse_due(str(date) or "-", self.bought)))
                    except ValueError as err:
                        raise UserError(f"{st.products.get(int(e['product_id']), {}).get('name', '?')}: {err}")
            for i, date in dates.items():
                x = self.lines[int(i)]
                if x.done:
                    raise UserError(f"{x.name} is in Grocy by now. Cancel and open the due dates again.")
                try:
                    new[int(i)] = importer.parse_due(str(date) or "-", self.bought)
                except ValueError as e:
                    raise UserError(f"{x.name}: {e}")
            for i, date in new.items():
                self.lines[i].due = date
            self.save()
            for e, date in edits:
                st.set_due(e, date)
            # one default per product: from an unopened package if there is one, then the earliest date
            best = {}
            for e, date in sorted(edits, key=lambda d: (str(d[0]["open"]) == "1", d[1])):
                best.setdefault(int(e["product_id"]), date)
            learned = sum(st.learn_due(pid, date, self.bought) for pid, date in best.items())
            return (f"Changed {len(edits)} due date{'s' if len(edits) != 1 else ''} in Grocy"
                    + (f", and the default due days of {learned} product{'s' if learned != 1 else ''}." if learned else ".")
                    ) if edits else ""

    def add(self, stock=True):
        with self.lock:
            if self.status not in ("ready", "products"):
                raise UserError("This receipt is busy or already added.")
            st = self.refresh()
            lines = importer.todo(self.lines)
            if not lines:
                raise UserError("Nothing is left to add.")
            if stock and (missing := [x.name for x in lines if not x.amount(st)]):
                raise UserError("Set the amount first: " + ", ".join(missing))
            names = [importer.norm(x.new["name"]) for x in lines if x.new]
            if len(names) != len(set(names)):
                raise UserError("Two new products have the same name.")
            self.set("adding")
            self.told, self.only = False, not stock
        threading.Thread(target=self.finish, args=(self._add, stock), daemon=True).start()

    adding = threading.Lock()  # one receipt at a time, so two can't create the same product

    def _add(self, stock):
        message = ""
        with Receipt.adding, self.lock:
            try:
                st = self.refresh()
                importer.add(self.rec, self.lines, st, choices, self.note, stock)
            except Exception as e:
                if not isinstance(e, NET):
                    traceback.print_exc()
                message = f"Stopped partway: {explain(e).rstrip('.')}. {'Add' if stock else 'Save'} again to continue; nothing is added twice."
            self.set("ready", message)
            if not message:
                self.settle()

    def undo(self):
        with self.lock:
            if self.status not in SETTLED or self.lines is None:
                raise UserError("This receipt is busy, try again in a moment.")
            st = importer.Stock(grocy)
            rows = st.purchases(self.note)
            used = [r for r in rows if st.touched(r)]
            for tid in dict.fromkeys(r["transaction_id"] for r in rows if r not in used):
                st.undo(tid, rows)
            self.set("ready")
            self.refresh()
            self.save()
            names = [st.products.get(int(r["product_id"]), {}).get("name", "?") for r in used]
            undone = len(rows) - len(used)
            return (f"Took {undone} purchase{'s' if undone != 1 else ''} out of the stock."
                    + (f" Kept, because they were used or changed since: {', '.join(names)}." if names else ""))

    def picture(self):
        """The receipt as a PNG"""
        out = io.BytesIO()
        try:
            img = reader.load_picture(self.pdf)
            Image.fromarray(((1 - img) * 255).round().astype("uint8")).save(out, "PNG")
            return out.getvalue()
        except reader.ReceiptError:  # not the usual kind of receipt, but there may be something to see
            r = subprocess.run(["pdftoppm", "-png", "-singlefile", "-scale-to-x", "1000", "-scale-to-y", "-1", str(self.pdf)],
                               capture_output=True, timeout=60)
            if r.returncode or not r.stdout:
                raise UserError("This PDF can't be shown.")
            return r.stdout

    def teach(self, char, sure=False):
        with self.lock:
            if self.status != "unknown":
                raise UserError("There is nothing to teach.")
            if len(char) != 1:
                raise UserError("Type exactly one character.")
            char = "0" if char == "O" else char  # they look the same on a receipt
            glyphs = reader.load_glyphs()
            key = char
            if char in glyphs:
                if not sure:
                    return False
                key = next(f"{char}{n}" for n in range(2, 1000) if f"{char}{n}" not in glyphs)
            glyphs[key] = self.unknown[0]["cell"]
            reader.save_glyphs(glyphs)
            self.set("reading")
            self.told = False
        jobs.put((self.finish, (self.read,)))
        return True

    @classmethod
    def upload(cls, pdf):
        if not pdf.startswith(b"%PDF"):
            raise UserError("That isn't a PDF file.")
        rid = hashlib.sha256(pdf).hexdigest()[:16]
        with cls.lock:
            old = cls.all.get(rid)
            if old and old.status != "failed":
                return old
            r = cls.all[rid] = cls(rid)
            r.pdf.write_bytes(pdf)
        jobs.put((r.finish, (r.read,)))
        return r

    @classmethod
    def restore(cls):
        """Receipts from before a restart."""
        for pdf in sorted(RECEIPTS.glob("*.pdf")):
            r = cls.all[pdf.stem] = cls(pdf.stem)
            try:
                meta = json.loads(r.meta.read_text())
                r.rec = meta["rec"]
            except (OSError, ValueError, KeyError):
                meta = {}
            r.only = meta.get("only", False)
            r.left = meta.get("left", None if meta.get("added") else [])
            r.due = meta.get("due", {})
            r.told = meta.get("told", bool(r.rec))  # a restart isn't news
            if not r.rec:
                jobs.put((r.finish, (r.read,)))
            elif meta.get("added"):
                r.set("added")  # products are looked up when it's opened
            elif meta.get("products"):
                r.set("products")
            else:
                r.set("matching")
                jobs.put((r.finish, (r.match,)))

    def open(self):
        if self.status in ("added", "products") and self.lines is None:
            self.set("matching")
            jobs.put((self.match, ()))

    def remove(self):
        with Receipt.lock:
            if self.status in BUSY:
                raise UserError("This receipt is busy, try again in a moment.")
            Receipt.all.pop(self.id, None)
        self.pdf.unlink(missing_ok=True)
        self.meta.unlink(missing_ok=True)


# --- products: links, prices, differences ------------------------------------

sold_lock = threading.Lock()


def mark_sold(shop, pid, sold):
    with sold_lock:
        data = shops.load_not_sold()
        hits = data.setdefault(shop, set())
        (hits.discard if sold else hits.add)(pid)
        shops.save_not_sold(data)


def product_list():
    codes, missing, differ, away = {}, shops.load_not_sold(), Prices.differences(), Prices.away()
    for b in grocy.get("objects/product_barcodes"):
        codes.setdefault(int(b["product_id"]), []).append(b["barcode"])
    units = {int(u["id"]): u["name"] for u in grocy.get("objects/quantity_units")}
    products = [p for p in grocy.get("objects/products") if str(p.get("active", 1)) == "1"]
    parents = {int(p["parent_product_id"]) for p in products if p.get("parent_product_id")}
    out = []
    for p in products:
        pid, uf, links = int(p["id"]), p.get("userfields") or {}, {}
        for s in shops.SHOPS:
            link, price = (uf.get(f"{s}_link") or "").strip(), uf.get(f"{s}_price")
            links[s] = {"price": float(price) if price not in (None, "") else None, "link": link or None,
                        "sale": str(uf.get(f"{s}_discount")) == "1", "away": bool(link) and s in away.get(pid, ()),
                        "updated": str(uf.get(f"{s}_updated") or "")[:10],
                        "state": "never" if pid in missing.get(s, ()) else "linked" if link
                        else "group" if pid in parents else "open"}
        out.append({"id": pid, "name": p["name"], "unit": units.get(int(p["qu_id_stock"])),
                    "kcal": float(p.get("calories") or 0) or None, "barcodes": codes.get(pid, []),
                    "shops": links, "differences": differ.get(pid, [])})
    return sorted(out, key=lambda p: p["name"].lower())


def candidates(shop, query):
    s = shops.SHOPS[shop]
    return [{"text": s.line(c), "url": c["url"], "image": c.get("image")} for c in s.suggest(query)]


def link_product(shop, pid, body):
    s, do = shops.SHOPS[shop], body.get("do")
    if do == "link":
        url = str(body.get("url") or "").strip()
        host = urllib.parse.urlparse(url).hostname or ""
        if not url.startswith("https://") or not (host == f"{shop}.ee" or host.endswith(f".{shop}.ee")):
            raise UserError(f"That isn't a {s.label} link.")
        shops.ensure_fields(grocy)
        grocy.put(f"userfields/products/{pid}", {f"{shop}_link": url})
        mark_sold(shop, pid, True)
        Prices.keep(shops.check(grocy, only={pid}))  # price, size, nutrition and comparison at once
    elif do in ("never", "clear"):
        shops.ensure_fields(grocy)
        grocy.put(f"userfields/products/{pid}", {f"{shop}_link": "", **{f: "" for f in s.fields}})
        mark_sold(shop, pid, do == "clear")
        Prices.forget(pid)
    else:
        raise UserError("Unknown action.")


def settle_difference(pid, shop):
    """Use one shop's size and nutrition, or "keep" what Grocy has; either way stop showing it."""
    row = Prices.rows.get(str(pid))
    if not row:
        raise UserError("Run the price check again first.")
    if shop in shops.SHOPS and row.get(shop):
        shops.use_shop(grocy, shops.Units(grocy), row, shop)
    Prices.settled[str(pid)] = row["differences"]
    Prices.save()


# --- daily price check -------------------------------------------------------

def tell(title, body, urgency="normal", tag="grocy-shopping"):
    """Home Assistant notification; a phone if one is configured."""
    log("notify:", title, "|", body.replace("\n", " / "))
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    service = re.sub(r"^notify\.", "", (OPTIONS.get("notify_service") or "").strip())
    if service:
        page = panel_path(token)
        path, data = f"notify/{service}", {"title": title, "message": body, "data": {
            "tag": tag, **({"url": page, "clickAction": page} if page else {})}}
    else:
        path, data = "persistent_notification/create", {"title": title, "message": body,
                                                        "notification_id": tag.replace("-", "_")}
    req = urllib.request.Request(f"http://supervisor/core/api/services/{path}", data=json.dumps(data).encode(),
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20).close()
    except NET as e:
        log("notification failed:", explain(e))


def panel_path(token):
    """This app's own page in Home Assistant, for tapping a notification."""
    try:
        req = urllib.request.Request("http://supervisor/addons/self/info", headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return "/" + json.loads(r.read())["data"]["slug"]
    except (*NET, ValueError, KeyError):
        return None


shops.FIX_HINT = "Open Shopping → Products to link them."
shops.LOG_HINT = "Details are in the app's log."


class Prices:
    """The daily check, and what it last found for each product."""
    FILE = DATA / "last-check.json"
    lock = threading.RLock()
    running, progress = False, ""
    try:
        _d = json.loads(FILE.read_text())
    except (OSError, ValueError):
        _d = {}
    at, results = _d.get("at", ""), _d.get("results", {})
    rows, settled = _d.get("rows", {}), _d.get("settled", {})

    @classmethod
    def save(cls):
        with cls.lock:
            tmp = cls.FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"at": cls.at, "results": cls.results, "rows": cls.rows, "settled": cls.settled},
                                      ensure_ascii=False))
            tmp.replace(cls.FILE)

    @classmethod
    def keep(cls, report):
        with cls.lock:
            for r in report.rows:
                cls.rows[str(r["product"]["id"])] = {k: r[k] for k in ("rimi", "selver", "away", "differences")} | {
                    "product": {"id": r["product"]["id"]}}
        cls.save()

    @classmethod
    def forget(cls, pid):
        with cls.lock:
            cls.rows.pop(str(pid), None)
        cls.save()

    @classmethod
    def away(cls):
        with cls.lock:
            return {int(k): r.get("away", []) for k, r in cls.rows.items()}

    @classmethod
    def differences(cls):
        with cls.lock:
            return {int(k): r["differences"] for k, r in cls.rows.items()
                    if r["differences"] and cls.settled.get(k) != r["differences"]}

    @classmethod
    def start(cls):
        with cls.lock:
            if cls.running:
                return
            cls.running, cls.progress = True, ""
        threading.Thread(target=cls.run, daemon=True).start()

    @classmethod
    def run(cls):
        def progress(n, of, name):
            cls.progress = f"{n + 1} of {of}"
        log("price check started")
        try:
            report = shops.check(grocy, progress=progress)
            print(report.text(), flush=True)
            # differences already settled on the page aren't news
            report.issues = [i for i in report.issues if i["kind"] != "differs" or not any(
                r["product"]["name"] == i["product"] and cls.settled.get(str(r["product"]["id"])) == r["differences"]
                for r in report.rows)]
            cls.rows = {}
            cls.results = {s.label: report.summary(k) for k, s in shops.SHOPS.items()}
            cls.at = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
            cls.keep(report)
            shops.notify(report, tell)
        except Exception as e:
            if not isinstance(e, NET):
                traceback.print_exc()
            cls.results = {"Failed": explain(e)}
            tell("Grocy price check failed", explain(e), "critical")
        cls.running = False

    @classmethod
    def schedule(cls):
        """Every day at the configured time, or right after starting if that was missed."""
        hour, minute = map(int, OPTIONS["price_check_time"].split(":"))
        time.sleep(0 if DEV else 60)  # after a reboot Grocy needs a moment too
        tried = None
        while True:
            now = dt.datetime.now()
            today = now.date().isoformat()
            if (now.hour, now.minute) >= (hour, minute) and tried != today and not cls.at.startswith(today):
                tried = today
                if OPTIONS.get("grocy_api_key"):
                    cls.start()
            time.sleep(20)


# --- web server --------------------------------------------------------------

def state():
    with Receipt.lock:
        receipts = sorted((r.summary() for r in Receipt.all.values()),
                          key=lambda r: (r["status"] not in ("added", "products"), r["date"] or "9999"), reverse=True)
    return {"receipts": receipts, "configured": bool(OPTIONS.get("grocy_api_key")),
            "prices": {"running": Prices.running, "progress": Prices.progress, "time": OPTIONS["price_check_time"],
                       "at": Prices.at, "results": Prices.results}}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def handle_request(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not DEV and self.client_address[0] != INGRESS:
            self.close_connection = True
            return self.reply(403, {"error": "Only through Home Assistant."})
        if length > MAX_UPLOAD:
            self.close_connection = True
            return self.reply(413, {"error": "That file is too big."})
        raw = self.rfile.read(length)
        url = urllib.parse.urlparse(self.path)
        try:
            if self.command == "GET" and url.path == "/":
                return self.reply(200, (APP / "index.html").read_bytes(), "text/html; charset=utf-8")
            parts = url.path.strip("/").split("/")
            if parts[0] != "api":
                return self.reply(404, {"error": "Not found"})
            out = self.route(self.command, parts[1:], dict(urllib.parse.parse_qsl(url.query)), raw)
            self.reply(200, out, "image/png" if isinstance(out, bytes) else "application/json")
        except UserError as e:
            self.reply(400, {"error": str(e)})
        except NET as e:
            self.reply(502, {"error": explain(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (KeyError, IndexError, ValueError, TypeError) as e:
            traceback.print_exc()
            self.reply(400, {"error": f"Unexpected request ({type(e).__name__})."})
        except Exception as e:
            traceback.print_exc()
            self.reply(500, {"error": explain(e)})

    do_GET = do_POST = do_DELETE = handle_request

    def route(self, method, path, query, raw):
        if path == ["receipts"] and method == "POST":
            return Receipt.upload(raw).summary()
        body = json.loads(raw) if raw else {}
        match (method, *path):
            case ("GET", "state"):
                return state()
            case ("GET", "products"):
                return product_list()
            case ("GET", "candidates", shop):
                return candidates(shop, query["q"])
            case ("POST", "products", pid, "settle"):
                settle_difference(int(pid), body.get("shop"))
                return {}
            case ("POST", "products", pid, shop):
                link_product(shop, int(pid), body)
                return {}
            case ("POST", "prices"):
                Prices.start()
                return {}
            case (_, "receipts", rid, *rest):
                r = Receipt.all.get(rid)
                if not r:
                    raise UserError("That receipt isn't in the list any more.")
                match (method, *rest):
                    case ("GET",):
                        r.open()
                        out = r.view()
                        if out["status"] not in BUSY:
                            r.seen = time.monotonic()
                        return out
                    case ("GET", "picture"):
                        return r.picture()
                    case ("DELETE",):
                        r.remove()
                        return {}
                    case ("POST", "line", i):
                        r.change(int(i), body)
                        return r.view()
                    case ("POST", "due"):
                        return {"message": r.set_due(body.get("dates") or {}, body.get("stock") or {})}
                    case ("POST", "add"):
                        r.add(stock=body.get("stock", True) is not False)
                        return {}
                    case ("POST", "undo"):
                        return {"message": r.undo()}
                    case ("POST", "teach"):
                        return {"known": not r.teach(str(body["char"]).strip(), bool(body.get("sure")))}
                    case ("POST", "retry"):
                        if r.status == "failed":
                            r.set("reading")
                            r.told = False
                            jobs.put((r.finish, (r.match if r.rec else r.read,)))
                        return {}
        raise UserError("Unknown request.")


def main():
    Receipt.restore()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=Prices.schedule, daemon=True).start()
    http.server.ThreadingHTTPServer.daemon_threads = True
    server = http.server.ThreadingHTTPServer(("127.0.0.1" if DEV else "0.0.0.0", PORT), Handler)
    log(f"Grocy Shopping is running, {len(Receipt.all)} receipts, price check at {OPTIONS['price_check_time']}")
    if not OPTIONS.get("grocy_api_key"):
        log("No Grocy API key yet: add it on the Configuration tab.")
    server.serve_forever()


if __name__ == "__main__":
    main()
