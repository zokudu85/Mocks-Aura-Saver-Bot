# Copyright github.com/devgaganin

import os
import re
import asyncio
import random
import time
import requests
from threading import Thread
from urllib.parse import urljoin, urlparse, parse_qs

from bs4 import BeautifulSoup
from flask import Flask
from telethon import Button, TelegramClient, events

from config import API_ID, API_HASH, BOT_TOKEN, COOKIES, OWNER_ID


def _parse_ids(text):
    out = set()
    for p in re.split(r"[,\s]+", text or ""):
        try:
            out.add(int(p))
        except ValueError:
            pass
    return out


# Chats (channels/groups) where the bot also obeys, e.g. your private channel: ALLOWED_CHATS=-1001234567890
ALLOWED_CHATS = _parse_ids(os.getenv("ALLOWED_CHATS", ""))


def allowed(event):
    """You (OWNER_ID) anywhere, or anyone in a chat listed in ALLOWED_CHATS.
    If OWNER_ID is a chat id (a negative number such as your channel), that chat is allowed too,
    so the menu buttons work when you press them there."""
    chat = getattr(event, "chat_id", None)
    return event.sender_id == OWNER_ID or chat in ALLOWED_CHATS or (OWNER_ID < 0 and chat == OWNER_ID)


# Error / status messages remove themselves after this many seconds (0 = keep them). Files are never deleted.
try:
    NOTICE_SECONDS = int(os.getenv("NOTICE_SECONDS", "20") or 0)
except ValueError:
    NOTICE_SECONDS = 20


async def _delete_later(m):
    try:
        await asyncio.sleep(NOTICE_SECONDS)
        await m.delete()
    except Exception:
        pass


async def notice(event, text, reply=False):
    """Send a short status/error message that deletes itself after NOTICE_SECONDS."""
    m = await (event.reply(text) if reply else event.respond(text))
    if NOTICE_SECONDS > 0 and m is not None:
        asyncio.create_task(_delete_later(m))
    return m


# Delete the /fetch message you typed; a bold exam-name message takes its place and is pinned.
# Set DELETE_COMMANDS / PIN_EXAM to 0 in Render variables to turn them off.
DELETE_COMMANDS = os.getenv("DELETE_COMMANDS", "1") != "0"
PIN_EXAM = os.getenv("PIN_EXAM", "1") != "0"

# Nice names for the pinned exam-name message. Add your own lines: "fetch-name": "Name to show".
# Anything not listed shows the /fetch name in capitals.
EXAM_NAMES = {
    "sbipo": "SBI PO",
    "sbipopre19": "SBI PO Prelims 2019",
    "sbipopre22": "SBI PO Prelims 2022",
    "sbiclerkpre2020": "SBI Clerk Prelims 2020",
    "sbiclerkpre2022": "SBI Clerk Prelims 2022",
    "sbiclerkmain": "SBI Clerk Mains",
    "ibpsclerkmain": "IBPS Clerk Mains",
    "licasspre": "LIC ASSISTANT PRE",
    "practice": "PRACTICE QUESTIONS",
    "niclpre": "NICL PRE",
    "niclmain": "NICL MAINS",
    "niclase": "NICL ASSISTANT PRE",
    "licasm": "LIC ASSISTANT MAINS ",
}


def exam_label(key):
    return EXAM_NAMES.get(key, str(key).upper())


async def post_header(event, label, pin=None):
    """Bold exam-name message (pinned). It stands in for the /fetch message that gets deleted."""
    try:
        if CAPTION_STYLE:
            m = await event.respond(fancy_caption(f"**{label}**"), parse_mode="html")
        else:
            m = await event.respond(f"**{label}**")
    except Exception as e:
        print("could not post header:", repr(e))
        return None
    if (PIN_EXAM if pin is None else pin) and m is not None:
        try:
            await m.pin(notify=False)
        except Exception as e:
            print("could not pin:", repr(e))
    return m


async def remove_command(event):
    """Delete the command message you typed (channels/groups: the bot needs the 'Delete messages' right)."""
    if not DELETE_COMMANDS or not allowed(event):
        return
    try:
        await event.delete()
    except Exception as e:
        print("could not delete command:", repr(e))


async def msg_link(event, msg_id):
    """A link that jumps to a message of this chat. Channel/supergroup: t.me link. Private chat: tg:// link."""
    cid = event.chat_id
    if getattr(event, "is_channel", False):
        try:
            chat = await event.get_chat()
            if getattr(chat, "username", None):
                return f"https://t.me/{chat.username}/{msg_id}"
        except Exception:
            pass
        if cid is not None and cid < -1000000000000:
            return f"https://t.me/c/{-cid - 1000000000000}/{msg_id}"
        return None
    if cid is not None and cid > 0:
        return f"tg://openmessage?user_id={cid}&message_id={msg_id}"
    return None


def _vis_len(text):
    """Length Telegram counts for a message: UTF-16 units of the visible text (styled letters count double)."""
    return len(text.encode("utf-16-le")) // 2


async def send_summary(event, msg, ids, info):
    """Final message of a batch: ONE expandable quote with the Done/failed lines and a
    '[🐊TEST N (name)]' list, each entry linking to its file. Names are shortened if needed to fit one message.
    Very long batches (more than ~90 tests) continue in a second message because Telegram limits entities."""
    sty = serif_bold if CAPTION_STYLE else (lambda x: x)
    items = []
    for t in ids:
        if t in info:
            mid, title = info[t]
            items.append((t, title, await msg_link(event, mid)))
    per_message = 90 if CAPTION_STYLE else 45

    def build(chunk, first, label_of):
        rows_html, rows_vis = [], []
        for t, title, link in chunk:
            visible = label_of(t, title)
            label = htmllib.escape(visible)
            inner = label if CAPTION_STYLE else f"<b>{label}</b>"      # styled letters are already bold
            rows_html.append(f'<a href="{htmllib.escape(link, quote=True)}">{inner}</a>' if link else inner)
            rows_vis.append(visible)
        lines_html, vis_lines = [], []
        if first:
            lines_html.append("<b>" + htmllib.escape(sty(msg)) + "</b>")
            vis_lines.append(sty(msg))
        if rows_html:
            lines_html.append("📌 <b>" + sty("🛑🗿Tests") + "</b>")
            vis_lines.append("📌 " + sty("🛑🗿Tests"))
            lines_html += rows_html
            vis_lines += rows_vis
        return "\n".join(lines_html), _vis_len("\n".join(vis_lines))

    # Fit each message (Telegram limit 4096): full style, then plain names, then shorter names.
    ladder = [
        lambda t, n: sty(f"🐊TEST {t} ({n})"),
        lambda t, n: f"🐊{sty(f'TEST {t}')} ({n})",
    ]
    for width in (45, 35, 28, 22, 16, 10):
        ladder.append(lambda t, n, w=width: f"🐊{sty(f'TEST {t}')} ({n if len(n) <= w else n[: w - 1] + '…'})")
    ladder.append(lambda t, n: f"🐊{sty(f'TEST {t}')}")

    chunks = [items[i:i + per_message] for i in range(0, len(items), per_message)] or [[]]
    for idx, chunk in enumerate(chunks):
        body, vis = "", 0
        for label_of in ladder:
            body, vis = build(chunk, idx == 0, label_of)
            if vis <= 3900:
                break
        if CAPTION_STYLE:
            body = "<blockquote expandable>" + body + "</blockquote>"
        await event.respond(body, parse_mode="html", link_preview=False)


# Initialize the Telethon client
bot = TelegramClient("olive_bot", API_ID, API_HASH).start(bot_token=BOT_TOKEN)


@bot.on(events.NewMessage(pattern="/start"))
async def start(event):
    """Handle /start command"""
    lines = [
        "<b>Welcome to the Mock Extractor Bot!</b>",
        "",
        "Send <code>/menu</code> to pick an exam from buttons",
        "Send <code>/fetch exam testid</code> for oliveboard",
        "Send <code>/tb &lt;testbook link&gt;</code> for testbook",
        "Many tests: <code>/fetch exam 1,2,3</code> or <code>/fetch exam 1-6</code>",
        "Or send <code>/url &lt;full test link&gt;</code>",
        "",
        "<b><i>Example: <code>/fetch sbipo 1</code></i></b>",
        "",
        "<i><b>Powered by @TOP_BANKER</b></i>",
    ]
    text = "\n".join(lines)
    if CAPTION_STYLE:
        # style only the words; <code> blocks, tags and @handles stay as they are
        parts = re.split(r"(<code>.*?</code>|</?[a-z]+>|&[a-z]+;)", text)
        text = "<blockquote>" + "".join(p if (p.startswith("<") or p.startswith("&")) else serif_bold(p) for p in parts) + "</blockquote>"
    await event.reply(text, parse_mode="html")


# --- OLIVEBOARD ---

# Headers for HTTP requests
HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Encoding": "gzip, deflate, br, zstd",
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "keep-alive",
    "Cookie": COOKIES,
    "Host": "u1.oliveboard.in",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
    "sec-ch-ua": '"Not A(Brand";v="8", "Chromium";v="132", "Google Chrome";v="132"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

# Base URIs for different exam types
BASE_URIS = {
    "cgl1": "https://u1.oliveboard.in/exams/tests/?c=ssc2019&testid={test_id}",
    "chsl": "https://u1.oliveboard.in/exams/tests/?c=chsl&testid={test_id}",
    "chsl2": "https://u1.oliveboard.in/exams/tests/?c=chsl2&testid={test_id}",
    "sscmts": "https://u1.oliveboard.in/exams/tests/?c=sscmts&testid={test_id}",
    "ntpc1": "https://u1.oliveboard.in/exams/tests/?c=ntpc1&os=1&testid={test_id}",
    "ntpc2": "https://u1.oliveboard.in/exams/tests/?c=ntpc2&os=1&testid={test_id}",
    "rrbalp1": "https://u1.oliveboard.in/exams/tests/?c=rrbalp1&os=1&testid={test_id}",
    "rrbalp2": "https://u1.oliveboard.in/exams/tests/?c=rrbalp2&os=1&testid={test_id}",
    "rrbgrpd": "https://u1.oliveboard.in/exams/tests/?c=rrbgrpd&os=1&testid={test_id}",
    # Banking exams: every c= code below was taken from your own Oliveboard links
    "ibpsrrbasp": "https://u1.oliveboard.in/exams/tests/?c=ibpsrrbasp&testid={test_id}",
    "rrbpre": "https://u1.oliveboard.in/exams/tests/?c=ibpsrrbscp&testid={test_id}",
    "rrbpo": "https://u1.oliveboard.in/exams/tests/?c=ibpsrrbscp&testid={test_id}",
    "sbiclerkpre2020": "https://u1.oliveboard.in/exams/tests/?c=sbiclerkpre2020&testid={test_id}",
    "sbiclerkpre2022": "https://u1.oliveboard.in/exams/tests/?c=sbiclerkpre2022&testid={test_id}",
    "sbiclerkmain": "https://u1.oliveboard.in/exams/tests/?c=sbiclerkmain&testid={test_id}",
    "ibpsclerkmain": "https://u1.oliveboard.in/exams/tests/?c=ibpsclerkmain&testid={test_id}",
    "rrbassecpre": "https://u1.oliveboard.in/exams/tests/?c=rrbassecpre&testid={test_id}",
    "ibpsrrbassmains": "https://u1.oliveboard.in/exams/tests/combined.php?c=ibpsrrbsecas&os=1&testid={test_id}",
    "ibpsrrbscmen": "https://u1.oliveboard.in/exams/tests/?c=ibpsrrbscmen&testid={test_id}",
    "ibpsrrbscmhi": "https://u1.oliveboard.in/exams/tests/?c=ibpsrrbscmhi&testid={test_id}",
    "ibpsrrbsec": "https://u1.oliveboard.in/exams/tests/combined.php?c=ibpsrrbsec&os=1&testid={test_id}",
    "rrbclerksectional": "https://u1.oliveboard.in/exams/tests/?c=sectional&testid={test_id}",
    "rrbmainssec": "https://u1.oliveboard.in/exams/tests/?c=sectionalm&testid={test_id}",
    "engtests": "https://u1.oliveboard.in/exams/tests/?c=engtests&testid={test_id}",
    "sbiclsecmains": "https://u1.oliveboard.in/exams/tests/nocw.php?c=sbiclsecmains&os=1&testid={test_id}",
    "sbiclsecpre": "https://u1.oliveboard.in/exams/tests/?c=sbiclsecpre&testid={test_id}",
    "sbipo": "https://u1.oliveboard.in/exams/tests/?c=sbipo&testid={test_id}",
    "sbipopre19": "https://u1.oliveboard.in/exams/tests/?c=sbipopre19&testid={test_id}",
    "sbipopre22": "https://u1.oliveboard.in/exams/tests/?c=sbipopre22&testid={test_id}",
    "sbiposecpre": "https://u1.oliveboard.in/exams/tests/?c=sbiposecpre&testid={test_id}",
    "sbiposecmains": "https://u1.oliveboard.in/exams/tests/nocw.php?c=sbiposecmains&os=1&testid={test_id}",
    "licasspre": "https://u1.oliveboard.in/exams/tests/combined.php?c=licap&testid={test_id}",
    "practice": "https://u1.oliveboard.in/exams/tests/?c=practice&testid={test_id}",
    "niclpre": "https://u1.oliveboard.in/exams/tests/combined.php?c=nicl&testid={test_id}",
    "niclmain": "https://u1.oliveboard.in/exams/tests/combined.php?c=niclm&testid={test_id}",
    "niclase": "https://u1.oliveboard.in/exams/tests/combined.php?c=licase&testid={test_id}",
    "licasm": "https://u1.oliveboard.in/exams/tests/combined.php?c=licasm1&testid={test_id}",
}

def _is_olive(url):
    h = urlparse(url).netloc.lower().split(":")[0]
    return h == "oliveboard.in" or h.endswith(".oliveboard.in")


def get_page(url):
    """Blocking GET with your cookie. Redirects are followed only inside oliveboard.in,
    so the cookie never goes to any other site."""
    r = None
    for _ in range(6):
        if not _is_olive(url):
            break
        headers = dict(HEADERS)
        headers["Host"] = urlparse(url).netloc
        r = requests.get(url, headers=headers, timeout=30, allow_redirects=False)
        loc = r.headers.get("Location") if getattr(r, "is_redirect", False) else None
        if not loc:
            return r
        url = urljoin(url, loc)
    if r is not None:
        r.url = url  # where it wanted to go (not followed)
    return r


@bot.on(events.NewMessage(pattern=r"/raw (https://\S+)"))
async def raw_page(event):
    """/raw <any oliveboard.in link> -> the page exactly as the server sent it (no changes), as a file."""
    if not allowed(event):
        await notice(event, "Not allowed", reply=True)
        return
    url = event.pattern_match.group(1)
    if not _is_olive(url):
        await notice(event, "Only oliveboard.in links are supported.")
        return
    try:
        r = await asyncio.to_thread(get_page, url)
    except requests.exceptions.RequestException as e:
        await notice(event, f"Failed: {e}")
        return
    path = f"raw_{event.id}.html"
    with open(path, "wb") as f:
        f.write(r.content)
    try:
        await event.respond(f"Status {r.status_code}\nFinal: {r.url}", file=path)
    finally:
        os.remove(path)


# Optional: your own test names. Key = "exam testid" exactly as in /fetch (or "c testid" from a /url link).
TEST_NAMES = {
    # "rrbclerk 1": "IBPS RRB PO PRELIMS MOCK 1",
}


def clean_name(text):
    text = re.sub(r"[^A-Za-z0-9 _-]", " ", str(text))
    return re.sub(r"\s+", " ", text).strip()[:100]


def test_title(html, exam, test_id):
    """Test name. Order: TEST_NAMES, title inside the page, exam + id."""
    names = {k.lower(): v for k, v in TEST_NAMES.items()}
    title = names.get(f"{exam} {test_id}".lower(), "")
    if not title:
        m = re.search(r"testQpid\s*=\s*'([^']+)'", html)
        title = m.group(1) if m else ""
    return clean_name(title) or clean_name(f"{exam} {test_id}")


def file_name_for(html, exam, test_id):
    """File name: '<test name>@TOP_BANKER.html'."""
    return f"{test_title(html, exam, test_id)}@TOP_BANKER.html"



def _page_url(url):
    """Test page address for a test, part.php or solution link."""
    q = parse_qs(urlparse(url).query)
    c = q.get("c", [""])[0]
    t = q.get("testid", [""])[0]
    path = urlparse(url).path.rstrip("/")
    if not c or not t or path.endswith(("/exams/tests", "/combined.php", "/nocw.php")):
        return url
    for tpl in BASE_URIS.values():
        if re.search(r"[?&]c=" + re.escape(c) + r"(&|$)", tpl):
            return tpl.format(test_id=t)
    return f"https://u1.oliveboard.in/exams/tests/?c={c}&testid={t}"


def _test_page_candidates(url):
    q = parse_qs(urlparse(url).query)
    c = q.get("c", [""])[0]
    t = q.get("testid", [""])[0]
    cands = [_page_url(url)]
    if c and t:
        base = "https://u1.oliveboard.in/exams/tests/"
        for u in (
            f"{base}part.php?c={c}&testid={t}&from=test",
            f"{base}part.php?c={c}&testid={t}",
            f"{base}?c={c}&testid={t}",
            f"{base}combined.php?c={c}&os=1&testid={t}",
            f"{base}nocw.php?c={c}&os=1&testid={t}",
            f"{base}part2c1.php?c={c}&testid={t}&from=test",
        ):
            if u not in cands:
                cands.append(u)
    return cands


def _is_test_page(text):
    return bool(re.search(r"firstQid\s*=\s*\d+", text) and re.search(r"secList\.push", text))


def fetch_test_page(url):
    """Blocking: the first address that really returns a test page. Returns (response or None, tried list)."""
    tried = []
    for u in _test_page_candidates(url):
        r = get_page(u)
        if r is None:
            continue
        ok = urlparse(r.url).netloc == "u1.oliveboard.in" and _is_test_page(r.text)
        tried.append((urlparse(u).path.rsplit("/", 1)[-1] or "tests/", r.status_code, len(r.text) // 1024))
        if ok:
            return r, tried
        if urlparse(r.url).netloc != "u1.oliveboard.in":
            return r, tried  # sent to the login page
    return None, tried


# File captions: quote block + bold serif letters (Unicode "Mathematical Bold", looks like bold Times/Georgia).
# Telegram cannot use real fonts, so this is the closest. Set CAPTION_STYLE=0 in Render variables for the plain caption.
CAPTION_STYLE = os.getenv("CAPTION_STYLE", "1") != "0"
_SERIF_BOLD = {}
for _i, _c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _SERIF_BOLD[_c] = chr(0x1D400 + _i)
for _i, _c in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _SERIF_BOLD[_c] = chr(0x1D41A + _i)
for _i, _c in enumerate("0123456789"):
    _SERIF_BOLD[_c] = chr(0x1D7CE + _i)


def serif_bold(text):
    """Latin letters and digits -> bold serif letters. @handles stay plain so they remain clickable."""
    out = []
    for part in re.split(r"(@\w+)", text):
        out.append(part if part.startswith("@") else "".join(_SERIF_BOLD.get(ch, ch) for ch in part))
    return "".join(out)


def fancy_caption(text):
    """Caption as HTML: bold serif letters, **bold** / __italic__ kept, all inside one quote block."""
    t = htmllib.escape(serif_bold(text), quote=False)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    t = re.sub(r"__(.+?)__", r"<i>\1</i>", t, flags=re.S)
    return "<blockquote>" + t + "</blockquote>"


async def _fail(event, reasons, test_id, msg, short, code="fail"):
    """Batch (/fetch 1-30): remember a one-line reason for the final summary. Single test: say it now."""
    if reasons is not None:
        reasons[test_id] = short
    else:
        await notice(event, msg)
    return code


def _ranges(ids):
    """['11','12','13','15'] -> '11-13, 15'"""
    nums = sorted({int(i) for i in ids if str(i).isdigit()})
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ", ".join(out)


async def send_test(event, url, caption, exam, test_id, reasons=None, info=None):
    """Attempted test -> ONE offline HTML (all sections + result page) that never sends anything to Oliveboard."""
    candidates = solution_urls(url)
    if not candidates:
        return await _fail(event, reasons, test_id, "The link must contain c= and testid=.", "the link is missing c= or testid=")
    sol = None
    for cand in candidates:
        try:
            r = await asyncio.to_thread(get_page, cand)
            r.raise_for_status()
        except requests.exceptions.RequestException as e:
            if sol is None and cand == candidates[-1]:
                return await _fail(event, reasons, test_id, f"Failed to fetch test {test_id}: {e}", f"network error ({str(e)[:60]})")
            continue
        if urlparse(r.url).netloc != "u1.oliveboard.in":
            await notice(event, "Login required. Your cookies have expired. Please update AUTH_CODE with fresh cookies.")
            return "login"
        if sol is None:
            sol = r
        if "questionssols" in r.text:            # this address really holds the questions and answers
            sol = r
            break
    if sol is None:
        return await _fail(event, reasons, test_id, f"Failed to fetch test {test_id}.", "network error")
    have_sol = bool(await asyncio.to_thread(parse_solution, sol.text))

    try:
        response, tried = await asyncio.to_thread(fetch_test_page, url)
    except requests.exceptions.RequestException as e:
        return await _fail(event, reasons, test_id, f"Failed to fetch test {test_id}: {e}", f"network error ({str(e)[:60]})")
    if response is None:
        return await _fail(
            event, reasons, test_id,
            f"Test {test_id}: Oliveboard did not return the actual test page (an empty page came back). "
            "The exam code or test number may be wrong, or this test may not be available in your account. "
            "Please open the same test in your browser first. If it opens there, send its link with /raw <link> and share the file.",
            "Oliveboard did not return the test page",
            code="nopage",
        )
    if urlparse(response.url).netloc != "u1.oliveboard.in":
        await notice(event, "Login required. Your cookies have expired. Please update AUTH_CODE with fresh cookies.")
        return "login"

    note = ""
    html = None
    if have_sol:
        try:
            html = await asyncio.to_thread(build_combined, response.text, sol.text, url)
        except Exception as e:
            print("combined failed:", repr(e))
            note = f"\n\n ⚠️🚨 The full file could not be built from the solution page ({e}). Only the questions file has been sent."
    if html is None:
        try:
            html = await asyncio.to_thread(build_basic, response.text, url)
        except Exception as e:
            print("build failed:", repr(e))
            return await _fail(event, reasons, test_id, f"Test {test_id}: the offline file could not be built ({e}).", f"the offline file could not be built ({str(e)[:70]})")
        if not note:
            note = "\n\n🚨 WITHOUT SOLUTION"

    title = test_title(response.text, exam, test_id)
    file_name = f"{title}@TOP_BANKER.html"
    caption = caption.replace("{test_name}", title) + note
    with open(file_name, "w", encoding="utf-8") as f:
        f.write(html)
    try:
        if CAPTION_STYLE:
            sent = await event.respond(fancy_caption(caption), file=file_name, parse_mode="html")
        else:
            sent = await event.respond(caption, file=file_name)
        if info is not None and getattr(sent, "id", None):
            info[test_id] = (sent.id, title)
    finally:
        os.remove(file_name)
    return "ok"


MAX_TESTS = 70     # max tests per /fetch command
GAP_SECONDS = 2    # pause between tests (keeps Telegram and your Oliveboard account safe)


def parse_ids(text):
    """'1,2,3' or '1-6' or '1 2 3' -> ['1','2','3'] (no duplicates, order kept)."""
    ids = []
    for part in re.split(r"[,\s]+", text.strip()):
        if part.isdigit():
            ids.append(str(int(part)))
        elif "-" in part:
            lo, _, hi = part.partition("-")
            if lo.isdigit() and hi.isdigit() and 0 <= int(hi) - int(lo) < 500:
                ids.extend(str(i) for i in range(int(lo), int(hi) + 1))
    return list(dict.fromkeys(ids))


@bot.on(events.NewMessage(pattern=r"/fetch (\w+) ([\d,\s-]+)"))
async def fetch_exam(event):
    """/fetch exam 1   or   /fetch exam 1,2,3   or   /fetch exam 1-6"""
    try:
        await _do_fetch(event)
    finally:
        await remove_command(event)


async def _do_fetch(event):
    if not allowed(event):
        await notice(event, "Not allowed", reply=True)
        return
    await _fetch_batch(event, event.pattern_match.group(1).lower(), event.pattern_match.group(2))


async def _fetch_batch(event, exam, ids_text=None, ids=None, limit=None):
    """Fetch the tests in ids_text ('1-40', '1,2,5') or in the ready list ids for one exam;
    post the files and the summary. limit overrides MAX_TESTS (used by the menu's All button)."""
    ids = list(ids) if ids is not None else parse_ids(ids_text)
    cap = MAX_TESTS if limit is None else limit

    if exam not in BASE_URIS:
        await notice(event, "Invalid exam type! Supported types are: " + ", ".join(BASE_URIS.keys()))
        return
    if not ids:
        await notice(event, "Please enter valid test IDs, for example: `/fetch " + exam + " 1,2,3` or `/fetch " + exam + " 1-6`")
        return
    if len(ids) > cap:
        await notice(event, f"A maximum of {cap} tests is allowed per command. Processing the first {cap}.")
        ids = ids[:cap]

    await post_header(event, f"{exam_label(exam)}  |  Tests {_ranges(ids)}")
    done, failed, skipped = [], [], []
    reasons = {} if len(ids) > 1 else None
    info = {}
    miss = 0
    for n, test_id in enumerate(ids, 1):
        url = BASE_URIS[exam].format(test_id=test_id)
        caption = (
            "**🐊--->[Test Name: {test_name}]**\n"
            f"**🌟--->[Test ID: {test_id}]**\n"
            "**🛑--->[Type: For Re-Attempt]**\n**👉--->[ Powered by @TOP_BANKER ]**"
        )
        result = await send_test(event, url, caption, exam, test_id, reasons, info=info)
        if result == "ok":
            done.append(test_id)
            miss = 0
        else:
            failed.append(test_id)
            miss = miss + 1 if result == "nopage" else 0
        if result == "login":
            skipped = ids[n:]
            break
        if miss >= 3 and n < len(ids):
            skipped = ids[n:]
            break
        if n < len(ids):
            await asyncio.sleep(GAP_SECONDS)

    if len(ids) > 1:
        msg = f"Done: {len(done)}/{len(ids)}"
        if failed:
            by = {}
            for t in failed:
                by.setdefault((reasons or {}).get(t, "login/cookies"), []).append(t)
            msg += "\nNot delivered:"
            for why, lst in by.items():
                msg += f"\n• {_ranges(lst)}: {why}"
        await send_summary(event, msg, ids, info)


# ===== MENU (platform -> exam -> 1-20 / 1-40 / All) =====
# /menu shows platform buttons. Platform -> its exams -> "1-20", "1-40", "All". The menu message deletes itself
# after MENU_SECONDS without a tap. To add another platform, see the PLATFORMS section below.
MENU_SECONDS = int(os.getenv("MENU_SECONDS", "60") or 60)
ALL_LIMIT = int(os.getenv("ALL_LIMIT", "150") or 150)          # the most tests the "All" button will try
MENU_COLUMNS = 2
_menu_timers = {}                                              # (chat id, message id) -> auto-delete task


def _menu_touch(chat_id, msg_id):
    """(Re)start the auto-delete timer of a menu message."""
    key = (chat_id, msg_id)
    old = _menu_timers.pop(key, None)
    if old is not None:
        old.cancel()

    async def _kill():
        try:
            await asyncio.sleep(MENU_SECONDS)
            _menu_timers.pop(key, None)
            await bot.delete_messages(chat_id, [msg_id])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("could not delete the menu:", repr(e))

    _menu_timers[key] = asyncio.create_task(_kill())


def _menu_forget(chat_id, msg_id):
    task = _menu_timers.pop((chat_id, msg_id), None)
    if task is not None:
        task.cancel()


# ----- PLATFORMS -----
# Each platform has:  label    -> text on its button
#                     enabled  -> True shows the button in /menu
#                     exams    -> {"fetch-name": "Button text"}  (or a function returning that dict)
#                     fetch    -> async function(event, exam, ids): downloads the tests in ids and posts the files
#                     all_ids  -> async function(exam) returning every test id, or None (then 1..ALL_LIMIT is tried)
async def ob_fetch(event, exam, ids):
    await _fetch_batch(event, exam, ids=ids, limit=ALL_LIMIT)


async def ob_all_ids(exam):
    """Every test id the exam's list page shows. If the page cannot be read: 1..ALL_LIMIT (it stops after 3 missing pages)."""
    m = re.search(r"[?&]c=(\w+)", BASE_URIS[exam])
    found = None
    if m:
        try:
            found, _why = await asyncio.to_thread(scan_list_page, m.group(1))
        except Exception:
            found = None
    if found:
        return [str(i) for i in sorted(int(t) for t in found)]
    return [str(i) for i in range(1, ALL_LIMIT + 1)]


def _ob_exams():
    return {k: exam_label(k) for k in BASE_URIS}      # every exam in BASE_URIS becomes a button


async def not_set_up(event, exam, ids):
    await notice(event, "This platform is not set up yet.")


PLATFORMS = {
    "ob": {"label": "OB", "enabled": True, "exams": _ob_exams, "fetch": ob_fetch, "all_ids": ob_all_ids},
}

# Slots 2 to 6 are ready but hidden. To use one: set "label", put your exams in "exams", point "fetch" at your own
# async function, and change "enabled" to True. Example (a second platform called Testbook):
#
# async def fetch_testbook(event, exam, ids):
#     for test_id in ids:
#         ...download this test and send it with: await event.respond("caption", file="file.html")
#
# PLATFORMS["p2"] = {"label": "Testbook", "enabled": True,
#                    "exams": {"sscmain": "SSC CGL Mains", "bankpo": "Bank PO"},
#                    "fetch": fetch_testbook, "all_ids": None}
for _n in range(2, 7):
    PLATFORMS[f"p{_n}"] = {"label": f"Platform {_n}", "enabled": False, "exams": {}, "fetch": not_set_up, "all_ids": None}


def _exams_of(platform):
    ex = platform["exams"]
    return dict(ex() if callable(ex) else ex)


def _rows(buttons):
    return [buttons[i:i + MENU_COLUMNS] for i in range(0, len(buttons), MENU_COLUMNS)]


def _view_platforms():
    buttons = [Button.inline(p["label"], data=f"m:p:{pid}".encode()) for pid, p in PLATFORMS.items() if p.get("enabled")]
    if not buttons:
        return "**No platform is set up yet.**", []
    return "**Select a platform**", _rows(buttons)


def _view_exams(pid):
    p = PLATFORMS[pid]
    buttons = [Button.inline(label, data=f"m:e:{pid}:{key}".encode()) for key, label in _exams_of(p).items()]
    return f"**{p['label']}**\nSelect an exam", _rows(buttons) + [[Button.inline("⬅ Back", data=b"m:h")]]


def _view_ranges(pid, key):
    p = PLATFORMS[pid]
    label = _exams_of(p).get(key, key)
    row = [Button.inline(text, data=f"m:r:{pid}:{key}:{how}".encode()) for text, how in (("1-20", "20"), ("1-40", "40"), ("All", "all"))]
    return f"**{label}**\nHow many tests?", [row, [Button.inline("⬅ Back", data=f"m:p:{pid}".encode())]]


@bot.on(events.NewMessage(pattern=r"/whoami"))
async def whoami(event):
    """Shows the user id and chat id the bot sees (use them for OWNER_ID and ALLOWED_CHATS in Render)."""
    await notice(event, f"User ID: {event.sender_id}\nChat ID: {event.chat_id}\nAllowed: {'yes' if allowed(event) else 'no'}", reply=True)


@bot.on(events.NewMessage(pattern=r"/menu"))
async def menu_cmd(event):
    """/menu -> platform buttons. Tap a platform, then an exam, then 1-20, 1-40 or All."""
    if not allowed(event):
        await notice(event, "Not allowed", reply=True)
        return
    try:
        text, rows = _view_platforms()
        m = await event.respond(text, buttons=rows or None)
        if m is not None and rows:
            _menu_touch(event.chat_id, m.id)
    finally:
        await remove_command(event)


@bot.on(events.CallbackQuery(pattern=rb"m:.*"))
async def menu_click(event):
    if not allowed(event):
        await event.answer("Not allowed", alert=True)
        return
    parts = event.data.decode().split(":")
    chat_id, msg_id = event.chat_id, event.message_id
    try:
        kind = parts[1]
        if kind == "h":
            text, rows = _view_platforms()
        elif kind == "p" and PLATFORMS[parts[2]].get("enabled"):
            text, rows = _view_exams(parts[2])
        elif kind == "e" and parts[3] in _exams_of(PLATFORMS[parts[2]]) and PLATFORMS[parts[2]].get("enabled"):
            text, rows = _view_ranges(parts[2], parts[3])
        elif kind == "r" and PLATFORMS[parts[2]].get("enabled") and parts[3] in _exams_of(PLATFORMS[parts[2]]):
            await _menu_run(event, parts[2], parts[3], parts[4])
            return
        else:
            raise KeyError(kind)
    except (IndexError, KeyError):
        await event.answer("This button is no longer valid", alert=True)
        return
    await event.answer()
    await event.edit(text, buttons=rows)
    _menu_touch(chat_id, msg_id)


async def _menu_run(event, pid, key, how):
    """A range button was tapped: remove the menu and fetch."""
    p = PLATFORMS[pid]
    await event.answer()
    _menu_forget(event.chat_id, event.message_id)
    try:
        await event.delete()
    except Exception as e:
        print("could not delete the menu:", repr(e))
    if how in ("20", "40"):
        ids = [str(i) for i in range(1, int(how) + 1)]
    else:
        fn = p.get("all_ids")
        ids = await fn(key) if fn else None
        if not ids:
            ids = [str(i) for i in range(1, ALL_LIMIT + 1)]
    await p["fetch"](event, key, ids)


# ===== TESTBOOK (menu platform "TB") =====
# Your Testbook token goes in the Render variable TB_AUTH (never in this file).
#   /tb <test link or 24-character test id>   (several links/ids allowed, add "hn" for Hindi)
#   /tbraw <test id>                          (sends the raw data Testbook returned, to inspect its fields)
# Menu: TB -> exam -> 1-20 / 1-40 / All. Those buttons take the first 20 / 40 / all ids of the exam's list below.
TB_AUTH = os.getenv("TB_AUTH", "").strip()
TB_API = "https://api.testbook.com/api/v2/tests/{test_id}"
TB_LANG = "hn" if os.getenv("TB_LANG", "en").strip().lower() in ("hn", "hindi") else "en"

# Exams under the TB button.  "fetch-name": {"label": "Button text", "tests": ["test id", ...]}
# A Testbook link looks like https://testbook.com/TS-ibps-rrb-clerk/tests/6a9aa83d1d30e55984e2ecb7 -> the id is the long code.
TB_TESTS = {
    "ibpsrrbclerk": {"label": "IBPS RRB Clerk", "tests": ["6a9aa83d1d30e55984e2ecb7"]},
}

_TB_ID = re.compile(r"[0-9a-fA-F]{24}")


def tb_ids(text):
    """Every 24-character test id found in a link / text, without repeats, in order."""
    out = []
    for m in _TB_ID.findall(text or ""):
        m = m.lower()
        if m not in out:
            out.append(m)
    return out


def _tb_token():
    """TB_AUTH may be the token itself, or a pasted cookie string that contains it."""
    t = TB_AUTH
    m = re.search(r"auth_code=([^;\s]+)", t)
    if m:
        return m.group(1)
    jwts = re.findall(r"eyJ[\w\-]+\.[\w\-]+\.[\w\-]*", t)
    if jwts:
        return max(jwts, key=len)
    return t


def tb_get(test_id):
    """Blocking. Returns (data, 'ok') or (None, reason). The token is never shown in any message."""
    if not TB_AUTH:
        return None, "notoken"
    try:
        r = requests.get(
            TB_API.format(test_id=test_id),
            params={"auth_code": _tb_token(), "X-Tb-Client": "web,1.2", "language": "English"},
            headers={"Cookie": TB_AUTH} if "=" in TB_AUTH else None,
            timeout=40,
        )
    except requests.exceptions.RequestException:
        return None, "network error"          # the library's error text contains the URL (and token): do not pass it on
    if r.status_code in (401, 403):
        return None, "login"
    try:
        js = r.json()
    except ValueError:
        return None, f"unexpected reply (HTTP {r.status_code})"
    if not isinstance(js, dict) or not js.get("success", False) or not isinstance(js.get("data"), dict):
        return None, "the test is not available in your account, or the ID is wrong"
    return js["data"], "ok"


def _tb_fix(text):
    """//storage.googleapis.com/... -> https://storage.googleapis.com/... (without doubling an existing https:)."""
    return re.sub(r"(?<!https:)(?<!http:)//storage\.googleapis\.com", "https://storage.googleapis.com", text or "")


def tb_html(data, lang):
    """One offline page: every section, every question (with its passage) and its options."""
    un = htmllib.unescape
    title = un(str(data.get("title") or "Test Questions"))
    course = un(str(data.get("course") or ""))
    page = [
        '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">',
        f"<title>{htmllib.escape(title)}</title>",
        '<link href="https://fonts.googleapis.com/css2?family=Roboto:wght@400;700&display=swap" rel="stylesheet">',
        "<style>body{font-family:'Roboto',sans-serif;background:#f4f4f9;color:#333;margin:0;padding:0}"
        ".container{max-width:800px;margin:20px auto;padding:20px;background:#fff;border-radius:8px;box-shadow:0 4px 8px rgba(0,0,0,.1)}"
        "h1{text-align:center;color:#4caf50}h2{text-align:center;color:#2196f3;font-size:1.2rem}"
        ".question-box{margin:20px 0;padding:15px;background:#e8f5e9;border-left:5px solid #4caf50;border-radius:8px;overflow-x:auto}"
        ".question-box h3{margin:0;font-size:1.2rem;color:#333}"
        ".comp{font-size:1rem;color:#555;margin:10px 0;padding:10px;background:#f9f9f9;border-left:4px solid #2196f3;border-radius:5px}"
        ".options{list-style-type:none;padding:0;margin:10px 0 0}"
        ".options li{margin:5px 0;padding:10px 15px;background:#fff;border:1px solid #ccc;border-radius:5px}"
        "img{max-width:100%;height:auto}footer{text-align:center;margin:20px 0;font-size:.8rem;color:#999}</style>",
        '<script async src="https://cdnjs.cloudflare.com/ajax/libs/mathjax/2.7.7/MathJax.js?config=TeX-MML-AM_CHTML"></script>',
        '</head><body><div class="container">',
        f"<h1>{htmllib.escape(title)}</h1>",
    ]
    if course:
        page.append(f"<h2>Course: {htmllib.escape(course)}</h2>")
    for section in data.get("sections") or []:
        page.append(f"<h3>Section: {htmllib.escape(un(str(section.get('title') or 'Section')))}</h3>")
        for i, q in enumerate(section.get("questions") or [], start=1):
            body = q.get(lang) or q.get("en") or {}
            page.append(f'<div class="question-box"><h3>Question {i}:</h3>')
            comp = body.get("comp")
            if comp:
                page.append(f'<div class="comp">{_tb_fix(un(str(comp)))}</div>')
            page.append(f"<p>{_tb_fix(un(str(body.get('value') or 'No question text available')))}</p><ul class='options'>")
            for opt in body.get("options") or []:
                page.append(f"<li>{_tb_fix(un(str((opt or {}).get('value') or '')))}</li>")
            page.append("</ul></div>")
    page.append(f"</div><footer>Powered by {WATERMARK_TEXT}</footer>{WATERMARK_HTML}</body></html>")
    return "".join(page)


_TB_CORRECT = {"correctoption", "correctanswer", "correctans", "answer", "ans", "rightoption", "rightanswer", "correct", "correctopt", "correctindex", "correctchoice"}
_TB_SOL = {"sol", "solution", "explanation", "solutiontext", "soln"}
_TB_POS = {"posmarks", "positivemarks", "pos", "marks", "correctmarks", "mark"}
_TB_NEG = {"negmarks", "negativemarks", "neg", "negative", "wrongmarks", "penalty"}
_TB_TIME = {"duration", "totaltime", "testduration", "maxtime", "time"}


def _tb_structure(data):
    """Field names (and short samples) of the first section and first question: shows where answers/solutions/marks live."""
    lines = ["TOP LEVEL: " + ", ".join(f"{k}={type(v).__name__}" for k, v in data.items())]

    def walk(obj, path, depth):
        if depth > 4:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                sample = ""
                if isinstance(v, (str, int, float, bool)) or v is None:
                    sample = " = " + str(v).replace("\n", " ")[:40]
                lines.append(f"{path}.{k} ({type(v).__name__}){sample}")
                walk(v, f"{path}.{k}", depth + 1)
        elif isinstance(obj, list) and obj:
            lines.append(f"{path}[] has {len(obj)} items; first item:")
            walk(obj[0], path + "[0]", depth + 1)

    secs = data.get("sections") or []
    lines.append(f"sections: {len(secs)}")
    if secs:
        first = {k: v for k, v in secs[0].items() if k != "questions"}
        walk(first, "sections[0]", 2)
        qs = secs[0].get("questions") or []
        lines.append(f"sections[0].questions: {len(qs)}")
        if qs:
            walk(qs[0], "sections[0].questions[0]", 2)
    return "\n".join(lines)


def _tb_nk(k):
    return re.sub(r"[^a-z]", "", str(k).lower())


def _tb_find(d, names, depth=2):
    """First non-empty value whose key matches names, looking inside nested dicts too."""
    if not isinstance(d, dict):
        return None
    for k, v in d.items():
        if _tb_nk(k) in names and v not in (None, "", [], {}):
            return v
    if depth > 0:
        for v in d.values():
            if isinstance(v, dict):
                r = _tb_find(v, names, depth - 1)
                if r is not None:
                    return r
    return None


def _tb_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _tb_text(v):
    if isinstance(v, dict):
        v = v.get("value") or v.get("text") or ""
    return _tb_fix(htmllib.unescape(str(v or "")))


def tb_payload(data):
    """Testbook data -> compact dict for the offline interface. Finds the answer key, solutions, marks and time
    by looking for the usual field names; whatever is not found stays empty (the page then says so)."""
    sections, raw_keys, nopts = [], [], []
    for sec in data.get("sections") or []:
        qs = []
        for q in sec.get("questions") or []:
            en, hn = q.get("en") or {}, q.get("hn") or {}
            base = en or hn
            opts_raw = base.get("options") or []
            o = {"en": [_tb_text(x) for x in (en.get("options") or [])], "hn": [_tb_text(x) for x in (hn.get("options") or [])]}
            key = None
            for i, x in enumerate(opts_raw):               # a flag on the option itself is unambiguous
                if isinstance(x, dict) and any(_tb_nk(k) in ("iscorrect", "correct", "isanswer", "isright") and v in (True, 1, "1", "true", "True") for k, v in x.items()):
                    key = ("idx", i)
                    break
            if key is None:
                raw = _tb_find(q, _TB_CORRECT)
                if isinstance(raw, list) and raw:
                    raw = raw[0]
                if isinstance(raw, bool):
                    raw = None
                if isinstance(raw, str) and len(raw.strip()) == 1 and raw.strip().isalpha():
                    key = ("idx", ord(raw.strip().upper()) - 65)
                elif isinstance(raw, str):
                    for i, x in enumerate(opts_raw):
                        if isinstance(x, dict) and raw in (str(x.get("_id")), str(x.get("id"))):
                            key = ("idx", i)
                            break
                    if key is None and _tb_num(raw) is not None:
                        key = ("num", int(_tb_num(raw)))
                elif _tb_num(raw) is not None:
                    key = ("num", int(_tb_num(raw)))
            raw_keys.append(key)
            nopts.append(len(o["en"]) or len(o["hn"]))
            pos, neg = _tb_num(_tb_find(q, _TB_POS, 1)), _tb_num(_tb_find(q, _TB_NEG, 1))
            qs.append({
                "id": str(q.get("_id") or q.get("id") or ""),
                "q": {"en": _tb_text(en.get("value")), "hn": _tb_text(hn.get("value"))},
                "c": {"en": _tb_text(en.get("comp")), "hn": _tb_text(hn.get("comp"))},
                "o": o,
                "s": {"en": _tb_text(_tb_find(en, _TB_SOL, 1)), "hn": _tb_text(_tb_find(hn, _TB_SOL, 1))},
                "p": pos, "n": abs(neg) if neg is not None else None,
            })
        sections.append({"title": htmllib.unescape(str(sec.get("title") or "Section")), "qs": qs})
    # base of whole-number answers: a 0 means 0-based, a value equal to the option count means 1-based
    nums = [k[1] for k in raw_keys if k and k[0] == "num"]
    base = None
    if nums:
        if 0 in nums:
            base = 0
        elif max(nums) >= max(nopts or [0]) and max(nopts or [0]) > 0:
            base = 1
    flat = [q for sec in sections for q in sec["qs"]]
    found = 0
    for q, k, n in zip(flat, raw_keys, nopts):
        c = 0
        if k and k[0] == "idx" and 0 <= k[1] < n:
            c = k[1] + 1
        elif k and k[0] == "num" and base is not None:
            c = k[1] + (1 if base == 0 else 0)
            if not 1 <= c <= n:
                c = 0
        q["c_idx"] = c
        found += 1 if c else 0
    pos_all = [q["p"] for q in flat if q["p"]]
    marks_found = bool(pos_all)
    for q in flat:
        q["p"] = q["p"] if q["p"] else 1.0
        q["n"] = q["n"] if q["n"] is not None else (0.25 if not marks_found else 0.0)
    mins = _tb_num(_tb_find(data, _TB_TIME, 1))
    if mins and mins > 600:
        mins = mins / 60.0                                   # looks like seconds
    assumed = not mins
    if assumed:
        mins = max(10, round(len(flat) * 0.625))
    # section-wise mode: more than one section -> one section at a time, each with its own timer
    sec_secs, found_all = [], True
    for src, sec in zip(data.get("sections") or [], sections):
        m = _tb_num(_tb_find(src, _TB_TIME, 1))
        if m and m > 600:
            m = m / 60.0
        if m:
            sec_secs.append(int(round(m * 60)))
        else:
            found_all = False
            sec_secs.append(0)
    if not found_all:                                        # no per-section time: share the total by question count
        total = max(1, len(flat))
        sec_secs = [max(60, int(round(mins * 60 * len(sec["qs"]) / total))) for sec in sections]
    sectional = len(sections) > 1 and os.getenv("TB_SECTIONAL", "1") != "0"
    return {
        "sectional": sectional, "sec_secs": sec_secs, "sec_time_assumed": not found_all,
        "title": htmllib.unescape(str(data.get("title") or "Testbook Test")),
        "course": htmllib.unescape(str(data.get("course") or "")),
        "minutes": mins, "time_assumed": assumed,
        "has_key": found > 0, "key_count": found, "marks_assumed": not marks_found,
        "has_hn": any(q["q"]["hn"] for q in flat),
        "sections": sections,
    }


_TB_CSS = r"""
*{box-sizing:border-box}body{margin:0;font-family:Roboto,Arial,sans-serif;background:#f3f6fb;color:#1b2a3a}
.top{position:sticky;top:0;z-index:5;background:#1a56c9;color:#fff;padding:10px 14px;display:flex;justify-content:space-between;align-items:center;gap:8px}
.top b{font-size:15px}#timer{font-weight:700;background:#0d3b91;border-radius:8px;padding:4px 10px}
.bar{display:flex;flex-wrap:wrap;gap:8px;padding:10px 14px;align-items:center}
.chip{border:1px solid #c5d1e0;background:#fff;border-radius:18px;padding:6px 12px;font-size:13px;cursor:pointer}
.chip.on{background:#1a56c9;color:#fff;border-color:#1a56c9}
main{max-width:820px;margin:0 auto;padding:0 12px 120px}
.card{background:#fff;border-radius:12px;padding:14px;box-shadow:0 1px 4px rgba(20,50,90,.15);overflow-x:auto}
.comp{background:#eef4ff;border-left:4px solid #1a56c9;border-radius:6px;padding:10px;margin-bottom:10px;font-size:14px}
.qt{font-size:16px;line-height:1.55;margin:6px 0 12px}
.opt{display:flex;gap:10px;align-items:flex-start;border:1px solid #cfd8e6;border-radius:10px;padding:11px 12px;margin:8px 0;cursor:pointer;min-height:44px;background:#fff}
.opt b{min-width:22px}.opt.sel{border-color:#1a56c9;background:#e8f0ff}.opt.ok{border-color:#12803c;background:#e8f6ee}.opt.bad{border-color:#c62828;background:#fdeaea}
img{max-width:100%;height:auto}
.acts{position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid #d5deea;padding:8px;display:flex;gap:6px;flex-wrap:wrap;justify-content:center;z-index:6}
button{border:0;border-radius:8px;padding:10px 12px;font-size:14px;cursor:pointer;color:#fff;background:#1a56c9}
button.g{background:#6b7785}button.o{background:#e08a00}button.r{background:#c62828}button.v{background:#12803c}
#pal{position:fixed;inset:0;background:rgba(10,20,40,.55);display:none;z-index:9;align-items:flex-end;justify-content:center}
#pal .sheet{background:#fff;width:100%;max-width:820px;max-height:85vh;overflow:auto;border-radius:14px 14px 0 0;padding:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(46px,1fr));gap:8px;margin:10px 0}
.q{padding:10px 0;text-align:center;border-radius:8px;background:#e3e9f1;cursor:pointer;font-size:14px}
.q.a{background:#12803c;color:#fff}.q.m{background:#6a3fb5;color:#fff}.q.n{background:#e8590c;color:#fff}.q.cur{outline:3px solid #1a56c9}
.cards{display:flex;flex-wrap:wrap;gap:10px;margin:10px 0}.sc{flex:1 1 130px;background:#fff;border-radius:12px;padding:12px;box-shadow:0 1px 4px rgba(20,50,90,.15)}
.sc b{display:block;font-size:22px}table{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;font-size:13px}
th{background:#1a56c9;color:#fff;padding:8px 6px}td{padding:8px 6px;text-align:center;border-top:1px solid #e3e9f1}
.it{background:#fff;border-radius:12px;padding:12px 14px;margin:10px 0;border-left:5px solid #9aa7b5;box-shadow:0 1px 4px rgba(20,50,90,.15);overflow-x:auto}.it.c{border-left-color:#12803c}.it.w{border-left-color:#c62828}
details{margin:6px 0}summary{color:#1a56c9;cursor:pointer}.note{background:#fff7e0;border:1px solid #f0d58a;border-radius:8px;padding:8px 10px;font-size:13px;margin:8px 0}
"""

_TB_JS = r"""
var D=__DATA__,Q=[],lang='en',cur=0,ans={},mk={},seen={},tm={},submitted=false,t0=Date.now(),secIdx=0,left=D.sectional?D.sec_secs[0]:Math.round(D.minutes*60);
D.sections.forEach(function(s,si){s.qs.forEach(function(q,i){q.si=si;q.no=i+1;Q.push(q);});});
function $(i){return document.getElementById(i);}
function esc(t){return String(t).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
function L(o){return (o[lang]&&o[lang].length)?o[lang]:o.en&&o.en.length?o.en:o.hn;}
function T(o){return o[lang]||o.en||o.hn||'';}
function fmt(s){s=Math.max(0,Math.round(s));var m=Math.floor(s/60),x=s%60;return (m<10?'0':'')+m+':'+(x<10?'0':'')+x;}
function typeset(){try{if(window.MathJax&&MathJax.Hub)MathJax.Hub.Queue(["Typeset",MathJax.Hub]);}catch(e){}}
function stamp(){var n=Date.now();tm[cur]=(tm[cur]||0)+(n-t0);t0=n;}
function chips(){var h='';D.sections.forEach(function(s,i){h+='<span class="chip'+(Q[cur].si===i?' on':'')+'" onclick="go('+Q.indexOf(s.qs[0])+')">'+esc(s.title)+'</span>';});
  if(D.has_hn)h+='<span class="chip'+(lang==='en'?' on':'')+'" onclick="setLang(\'en\')">EN</span><span class="chip'+(lang==='hn'?' on':'')+'" onclick="setLang(\'hn\')">हि</span>';
  h+='<span class="chip" onclick="pal()">Palette</span>';$('bar').innerHTML=h;}
function render(){var q=Q[cur];seen[cur]=1;chips();var h='<div class="card"><b>'+esc(D.sections[q.si].title)+' &middot; Q'+q.no+'</b>';
  if(T(q.c))h+='<div class="comp" style="margin-top:8px">'+T(q.c)+'</div>';
  h+='<div class="qt">'+(T(q.q)||'No question text available')+'</div>';
  L(q.o).forEach(function(o,i){var c='opt';if(submitted){if(q.c_idx===i+1)c+=' ok';else if(ans[cur]===i+1)c+=' bad';}else if(ans[cur]===i+1)c+=' sel';
    h+='<div class="'+c+'" onclick="pick('+(i+1)+')"><b>'+String.fromCharCode(65+i)+'.</b><div>'+o+'</div></div>';});
  if(submitted){h+='<details open><summary>Solution</summary><div>'+(T(q.s)||'Solution not available.')+'</div></details>';}
  h+='</div>';$('card').innerHTML=h;
  $('acts').innerHTML=submitted?'<button class="g" onclick="prev()">Previous</button><button class="g" onclick="res()">Result</button><button onclick="next()">Next</button>':
   '<button class="g" onclick="prev()">Previous</button><button class="o" onclick="mark()">Mark &amp; Next</button><button class="r" onclick="clr()">Clear</button><button onclick="save()">Save &amp; Next</button><button class="v" onclick="ask()">'+(D.sectional?(secIdx<D.sections.length-1?'Submit Section':'Submit Test'):'Submit')+'</button>';
  typeset();window.scrollTo(0,0);}
function go(i){i=Math.max(0,Math.min(Q.length-1,i));if(D.sectional&&!submitted&&Q[i].si!==secIdx)return;stamp();cur=i;render();}
function next(){go(cur+1);}function prev(){go(cur-1);}
function pick(i){if(submitted)return;ans[cur]=i;render();}
function clr(){delete ans[cur];render();}
function save(){mk[cur]&&0;go(cur+1);}
function mark(){mk[cur]=1;go(cur+1);}
function setLang(l){lang=l;render();}
function pal(){var h='<div class="sheet"><b>Question palette</b><div class="grid">';
  Q.forEach(function(q,i){if(D.sectional&&!submitted&&q.si!==secIdx)return;var c='q';if(ans[i]&&mk[i])c+=' m';else if(ans[i])c+=' a';else if(mk[i])c+=' m';else if(seen[i])c+=' n';if(i===cur)c+=' cur';h+='<div class="'+c+'" onclick="closePal();go('+i+')">'+(D.sectional?q.no:i+1)+'</div>';});
  h+='</div><small>Green answered &middot; Orange not answered &middot; Purple marked &middot; Grey not visited</small><div style="margin-top:10px"><button class="g" onclick="closePal()">Close</button> <button class="v" onclick="closePal();ask()">'+(D.sectional?(secIdx<D.sections.length-1?'Submit Section':'Submit Test'):'Submit')+'</button></div></div>';
  $('pal').innerHTML=h;$('pal').style.display='flex';}
function closePal(){$('pal').style.display='none';}
function ask(){if(D.sectional){var n=0,t=0;Q.forEach(function(q,i){if(q.si===secIdx){t++;if(ans[i])n++;}});var last=secIdx>=D.sections.length-1;
  if(window.confirm((last?'Submit the test? ':'Submit this section? You cannot come back to it. ')+'Answered '+n+' of '+t+'.'))subSec();return;}
  var a=Object.keys(ans).length;if(window.confirm('Submit the test? Answered '+a+' of '+Q.length+'.'))submit();}
function subSec(){stamp();if(secIdx>=D.sections.length-1){submit();return;}secIdx++;left=D.sec_secs[secIdx];cur=Q.indexOf(D.sections[secIdx].qs[0]);closePal();render();}
function submit(){if(submitted)return;stamp();submitted=true;clearInterval(iv);closePal();res();}
function stat(i){var q=Q[i],a=ans[i];if(!a)return 'u';if(!q.c_idx)return 'x';return a===q.c_idx?'c':'w';}
function res(){var c=0,w=0,u=0,x=0,sc=0,mx=0,sec=D.sections.map(function(s){return {t:s.title,c:0,w:0,u:0,sc:0,tm:0};}),tt=0;
  Q.forEach(function(q,i){var s=stat(i),r=sec[q.si];mx+=q.p;tt+=(tm[i]||0)/1000;r.tm+=(tm[i]||0)/1000;
    if(s==='c'){c++;r.c++;sc+=q.p;r.sc+=q.p;}else if(s==='w'){w++;r.w++;sc-=q.n;r.sc-=q.n;}else{u++;r.u++;if(s==='x')x++;}});
  var att=c+w,h='<h2 style="margin:12px 0 2px">'+esc(D.title)+'</h2><div class="cards">';
  if(D.has_key)h+='<div class="sc"><span>Score</span><b>'+(Math.round(sc*100)/100)+' / '+(Math.round(mx*100)/100)+'</b></div><div class="sc"><span>Accuracy</span><b>'+(att?(c/att*100).toFixed(1):'0.0')+'%</b></div><div class="sc"><span>Correct</span><b>'+c+'</b></div><div class="sc"><span>Wrong</span><b>'+w+'</b></div>';
  h+='<div class="sc"><span>Attempted</span><b>'+Object.keys(ans).length+' / '+Q.length+'</b></div><div class="sc"><span>Skipped</span><b>'+(Q.length-Object.keys(ans).length)+'</b></div><div class="sc"><span>Time spent</span><b>'+fmt(tt)+'</b></div></div>';
  if(!D.has_key)h+='<div class="note">The answer key was not found in the data Testbook returned, so no score could be calculated.</div>';
  else if(D.marks_assumed)h+='<div class="note">Marking scheme not found in the data: +1 for a right answer and -0.25 for a wrong one is assumed.</div>';
  h+='<table><tr><th>Section</th><th>Score</th><th>Right</th><th>Wrong</th><th>Skipped</th><th>Time</th></tr>';
  sec.forEach(function(r){h+='<tr><td>'+esc(r.t)+'</td><td>'+(D.has_key?Math.round(r.sc*100)/100:'-')+'</td><td>'+r.c+'</td><td>'+r.w+'</td><td>'+r.u+'</td><td>'+fmt(r.tm)+'</td></tr>';});
  h+='</table><h3>Review</h3>';
  Q.forEach(function(q,i){var s=stat(i);h+='<div class="it '+(s==='c'||s==='w'?s:'')+'"><b>'+esc(D.sections[q.si].title)+' &middot; Q'+q.no+'</b> <small>'+(s==='c'?'Correct':s==='w'?'Wrong':s==='x'?'Answered':'Skipped')+'</small>';
    if(T(q.c))h+='<div class="comp" style="margin-top:6px">'+T(q.c)+'</div>';
    h+='<div class="qt">'+T(q.q)+'</div>';
    L(q.o).forEach(function(o,k){var cl='opt';if(q.c_idx===k+1)cl+=' ok';else if(ans[i]===k+1)cl+=' bad';h+='<div class="'+cl+'"><b>'+String.fromCharCode(65+k)+'.</b><div>'+o+'</div></div>';});
    h+='<details><summary>Solution</summary><div>'+(T(q.s)||'Solution not available.')+'</div></details></div>';});
  h+='<p><button onclick="location.reload()">Retake test</button></p>';
  $('bar').innerHTML=D.has_hn?'<span class="chip'+(lang==='en'?' on':'')+'" onclick="setLang2(\'en\')">EN</span><span class="chip'+(lang==='hn'?' on':'')+'" onclick="setLang2(\'hn\')">हि</span>':'';
  $('card').innerHTML=h;$('acts').style.display='none';window.scrollTo(0,0);typeset();}
function setLang2(l){lang=l;res();}
function tshow(){$('timer').textContent=(D.sectional?D.sections[secIdx].title+' \u00b7 ':'')+fmt(left);}
var iv=setInterval(function(){left--;tshow();if(left<=0){if(D.sectional)subSec();else submit();tshow();}},1000);
tshow();render();
"""


def tb_page(data, lang="en"):
    """Offline Testbook test: timer, sections, palette, mark for review, submit, result with answers and solutions."""
    p = tb_payload(data)
    js = json.dumps(p, ensure_ascii=True).replace("</", "<\\/")
    note = []
    if p["time_assumed"] and not p["sectional"]:
        note.append("Time limit not found in the data: %d minutes assumed." % p["minutes"])
    if p["sectional"]:
        note.append("Section-wise test: one section at a time, and you cannot return to a submitted section." + (" Section times were not found in the data, so the total time is shared by question count." if p["sec_time_assumed"] else ""))
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{htmllib.escape(p['title'])}</title><style>{_TB_CSS}</style>"
        '<script async src="https://cdnjs.cloudflare.com/ajax/libs/mathjax/2.7.7/MathJax.js?config=TeX-MML-AM_CHTML"></script></head><body>'
        f'<div class="top"><b>{htmllib.escape(p["title"])}</b><span id="timer"></span></div><div class="bar" id="bar"></div>'
        f'<main>{"".join(f"<div class=note>{n}</div>" for n in note)}<div id="card"></div></main><div class="acts" id="acts"></div><div id="pal" onclick="if(event.target===this)closePal()"></div>'
        f"{WATERMARK_HTML}<script>{_TB_JS.replace('__DATA__', js)}</script></body></html>"
    )


async def tb_deliver(event, header, jobs, lang=None):
    """jobs = [(number, test id)]. Posts the exam-name message, one file per test, then the summary list."""
    lang = lang or TB_LANG
    if not TB_AUTH:
        await notice(event, "Testbook is not set up: add your token as the Render variable TB_AUTH.")
        return
    await post_header(event, header)
    done, failed, info = [], {}, {}
    for n, (num, tid) in enumerate(jobs, 1):
        data, why = await asyncio.to_thread(tb_get, tid)
        if data is None and why == "login":
            await event.respond("Testbook login failed. Your TB_AUTH token has expired or is wrong. Update TB_AUTH and try again.")
            failed[num] = "login failed"
            break
        if data is None:
            failed[num] = why
        else:
            try:
                try:
                    html = await asyncio.to_thread(tb_page, data, lang)
                    has_key = '"has_key": true' in html
                except Exception as e:
                    print("testbook interface failed:", type(e).__name__)
                    html = await asyncio.to_thread(tb_html, data, lang)
                    has_key = False
                title = clean_name(htmllib.unescape(str(data.get("title") or "Testbook Test"))) or "Testbook Test"
                file_name = f"{title}@TOP_BANKER.html"
                with open(file_name, "w", encoding="utf-8") as f:
                    f.write(html)
                caption = (
                    f"**🐊--->[Test Name: {title}]**\n"
                    f"**🌟--->[Test ID: {tid[:8]}…]**\n"
                    "**🛑--->[Type: TESTBOOK]**\n**👉--->[ Powered by @TOP_BANKER ]**"
                ) + ("" if has_key else "\n\n🚨 WITHOUT ANSWERS")
                try:
                    if CAPTION_STYLE:
                        sent = await event.respond(fancy_caption(caption), file=file_name, parse_mode="html")
                    else:
                        sent = await event.respond(caption, file=file_name)
                finally:
                    os.remove(file_name)
                info[num] = (getattr(sent, "id", None), title)
                done.append(num)
            except Exception as e:
                print("testbook file failed:", type(e).__name__)
                failed[num] = "the file could not be built"
        if n < len(jobs):
            await asyncio.sleep(GAP_SECONDS)
    info = {k: v for k, v in info.items() if v[0]}
    if len(jobs) > 1:
        msg = f"Done: {len(done)}/{len(jobs)}"
        if failed:
            by = {}
            for t, why in failed.items():
                by.setdefault(why, []).append(t)
            msg += "\nNot delivered:" + "".join(f"\n• {_ranges(v)}: {k}" for k, v in by.items())
        await send_summary(event, msg, [num for num, _ in jobs], info)
    elif failed:
        await notice(event, f"Testbook: {list(failed.values())[0]}")


def _tb_exams():
    return {k: v["label"] for k, v in TB_TESTS.items()}


async def tb_menu_fetch(event, exam, ids):
    tests = TB_TESTS[exam]["tests"]
    jobs = [(i, tests[int(i) - 1]) for i in ids if str(i).isdigit() and 1 <= int(i) <= len(tests)]
    if not jobs:
        await notice(event, "No tests are saved for this exam yet. Add test ids to TB_TESTS in main.py, or use /tb <link>.")
        return
    await tb_deliver(event, f"{TB_TESTS[exam]['label']}  |  Tests {_ranges([n for n, _ in jobs])}", jobs)


async def tb_menu_all_ids(exam):
    return [str(i) for i in range(1, len(TB_TESTS[exam]["tests"]) + 1)]


PLATFORMS["p2"] = {"label": "TB", "enabled": bool(TB_AUTH), "exams": _tb_exams, "fetch": tb_menu_fetch, "all_ids": tb_menu_all_ids}


TB_FILE = "tb_tests.json"


def _tb_load():
    try:
        with open(TB_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        for k, v in saved.items():
            ent = TB_TESTS.setdefault(k, {"label": v.get("label") or k.upper(), "tests": []})
            for t in v.get("tests", []):
                if t not in ent["tests"]:
                    ent["tests"].append(t)
    except Exception:
        pass


_tb_load()


@bot.on(events.NewMessage(pattern=r"(?s)/tbadd (\w+)\s+(.+)"))
async def tb_add(event):
    """/tbadd <exam name> <links or test ids...>  -> saved under that exam; the menu's All button fetches them all."""
    if not allowed(event):
        await notice(event, "Not allowed", reply=True)
        return
    try:
        name = event.pattern_match.group(1).lower()
        ids = tb_ids(event.pattern_match.group(2))
        if not ids:
            await notice(event, "Send test links or 24-character test IDs after the exam name, for example: /tbadd ibpsrrbclerk <link> <link>")
            return
        ent = TB_TESTS.setdefault(name, {"label": name.upper(), "tests": []})
        new = [t for t in ids if t not in ent["tests"]]
        ent["tests"].extend(new)
        try:
            with open(TB_FILE, "w", encoding="utf-8") as f:
                json.dump({k: {"label": v["label"], "tests": v["tests"]} for k, v in TB_TESTS.items()}, f)
        except Exception as e:
            print("could not save tb tests:", repr(e))
        await notice(event, f"{ent['label']}: {len(new)} test(s) added, {len(ent['tests'])} saved in total. Use /menu → TB → {ent['label']} → All.")
    finally:
        await remove_command(event)


@bot.on(events.NewMessage(pattern=r"(?s)/tb (.+)"))
async def tb_cmd(event):
    """/tb <Testbook link(s) or test id(s)> [hn]"""
    if not allowed(event):
        await notice(event, "Not allowed", reply=True)
        return
    try:
        text = event.pattern_match.group(1)
        ids = tb_ids(text)
        if not ids:
            await notice(event, "Send a Testbook test link or the 24-character test ID, for example: /tb https://testbook.com/.../tests/6a9aa83d1d30e55984e2ecb7")
            return
        lang = "hn" if re.search(r"(?<![a-z])(hn|hindi)(?![a-z])", text.lower()) else TB_LANG
        jobs = [(str(i), t) for i, t in enumerate(ids, 1)]
        await tb_deliver(event, f"TESTBOOK  |  Tests {_ranges([n for n, _ in jobs])}", jobs, lang)
    finally:
        await remove_command(event)


@bot.on(events.NewMessage(pattern=r"(?s)/tbraw (.+)"))
async def tb_raw(event):
    """/tbraw <test id> -> the data Testbook returned, as a JSON file (use it to see which fields exist)."""
    if not allowed(event):
        await notice(event, "Not allowed", reply=True)
        return
    try:
        ids = tb_ids(event.pattern_match.group(1))
        if not ids:
            await notice(event, "Send the 24-character test ID: /tbraw <test id>")
            return
        data, why = await asyncio.to_thread(tb_get, ids[0])
        if data is None:
            await notice(event, "Testbook login failed. Update TB_AUTH." if why == "login" else f"Testbook: {why}")
            return
        text = json.dumps(data, ensure_ascii=False, indent=1)
        for secret in {TB_AUTH, _tb_token()}:
            if secret:
                text = text.replace(secret, "***")
        path = f"tb_{ids[0]}.json"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        report = _tb_structure(data)
        for secret in {TB_AUTH, _tb_token()}:
            if secret:
                report = report.replace(secret, "***")
        rpath = f"tb_{ids[0]}_fields.txt"
        with open(rpath, "w", encoding="utf-8") as f:
            f.write(report)
        try:
            await event.respond(f"Short field list for {ids[0]} (send this one to the developer; the JSON below is the full data)", file=rpath)
            await event.respond(f"Raw Testbook data for {ids[0]}", file=path)
        finally:
            os.remove(path)
            os.remove(rpath)
    finally:
        await remove_command(event)


# ===== MENU END =====


@bot.on(events.NewMessage(pattern=r"/url (https://u1\.oliveboard\.in/\S+)"))
async def fetch_url(event):
    """Fetches the question paper from a full Oliveboard test link."""
    try:
        await _do_url(event)
    finally:
        await remove_command(event)


async def _do_url(event):
    if not allowed(event):
        await notice(event, "Not allowed", reply=True)
        return
    url = event.pattern_match.group(1)
    caption = "**🫆 Test Name: {test_name}**\n**🌟 Type:FOR RE-ATTEMPT **\n**🪖Powered by @TOP_BANKER**"
    q = parse_qs(urlparse(url).query)
    code, tid = q.get("c", ["test"])[0], q.get("testid", ["x"])[0]
    await post_header(event, f"{exam_label(code)}  |  Test {tid}")
    await send_test(event, url, caption, code, tid)


DEFAULT_BASE_URL = "https://u1.oliveboard.in/exams/tests/"

WATERMARK_TEXT = "@TOP_BANKER"
WATERMARK_HTML = """<style>
#ba-watermark{position:fixed;inset:0;z-index:2147483000;pointer-events:none;overflow:hidden;display:flex;align-items:center;justify-content:center;user-select:none}
#ba-watermark span{font-family:Arial,Helvetica,sans-serif;font-weight:800;font-size:9vw;letter-spacing:.05em;white-space:nowrap;color:rgba(0,0,0,.07);transform:rotate(-30deg)}
@media print{#ba-watermark span{color:rgba(0,0,0,.12)}}
</style>
<div id="ba-watermark" aria-hidden="true"><span>%s</span></div>
""" % WATERMARK_TEXT


# Layout fix for PHONE mode only: question/directions on top, options below, whole page scrolls as one.
# Desktop mode (desktop site ON in the browser) keeps the original left/right layout.
# (display is NOT touched, because the test's own JS shows/hides each question with it.)
LAYOUT_STYLE = """<style id="stack-layout">
html.m-stack,html.m-stack body{height:auto !important;overflow:auto !important}
html.m-stack #left-container-post,html.m-stack #question-outer-pane,html.m-stack #question-inner-pane{height:auto !important;max-height:none !important;overflow:visible !important}
html.m-stack #question-outer-pane{position:relative !important;top:auto !important;min-height:0 !important;padding-bottom:10px !important}
html.m-stack #section-name-container,html.m-stack #question-no-bar,html.m-stack #main-back-button,html.m-stack #instructions-onbutton,html.m-stack #question-list-onbutton,html.m-stack #candidate-details-onbutton{position:static !important;height:auto !important;max-height:none !important}
html.m-stack #button-holder{position:static !important;float:none !important;width:100% !important;height:auto !important;margin:12px 0 !important;box-sizing:border-box !important;text-align:center}
html.m-stack #question-inner-pane{position:relative !important}
html.m-stack .question-outer-div,html.m-stack [id^="myquestion"],html.m-stack [id^="myanswer"],html.m-stack [id^="rightpane-answer"]{position:static !important;float:none !important;width:100% !important;left:auto !important;right:auto !important;top:auto !important;margin-left:0 !important;margin-right:0 !important;box-sizing:border-box !important}
html.m-stack .leftpane,html.m-stack .rightpane{position:static !important;left:auto !important;right:auto !important;top:auto !important;margin-left:0 !important;margin-right:0 !important;float:none !important;width:100% !important;height:auto !important;max-height:none !important;overflow:visible !important;box-sizing:border-box !important}
html.m-stack .leftpane{margin-bottom:12px !important;border-right:0 !important}
html.m-stack .rightpane{border-left:0 !important}
html.m-stack .leftpane img,html.m-stack .rightpane img{max-width:100% !important;height:auto !important}
</style>
<script>
(function(){try{
if(/Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent||"")){
document.documentElement.classList.add("m-stack");
var ids=["left-container-post","question-outer-pane"];
var flip=function(el){
if(el.id==="hover-con"||el.tagName==="SCRIPT")return;
var ps=getComputedStyle(el).position;
if(ps==="absolute"||ps==="fixed"){
el.style.setProperty("position","static","important");
el.style.setProperty("float","none","important");
el.style.setProperty("height","auto","important");
el.style.setProperty("left","auto","important");
el.style.setProperty("top","auto","important");
el.style.setProperty("margin-left","0","important");
}};
var fix=function(){ids.forEach(function(id){var p=document.getElementById(id);if(!p)return;
Array.prototype.forEach.call(p.children,flip);});
Array.prototype.forEach.call(document.querySelectorAll(".question-outer-div,.leftpane,.rightpane,[id^=myquestion],[id^=myanswer],[id^=rightpane-answer]"),flip);};
document.addEventListener("DOMContentLoaded",fix);
setInterval(fix,1000);
}
}catch(e){}})();
</script>
"""
# Safety: the test page can never send anything (answers, timings) anywhere. Only GET downloads
# of Oliveboard's own scripts/images/styles are left, so the page still looks the same.
GUARD_HTML = """<script>
(function(){try{
var X=XMLHttpRequest.prototype,o=X.open,s=X.send;
X.open=function(m){this.__m=String(m||"GET").toUpperCase();return o.apply(this,arguments);};
X.send=function(){if(this.__m!=="GET"){return;}return s.apply(this,arguments);};
if(navigator.sendBeacon){navigator.sendBeacon=function(){return true;};}
if(window.fetch){var f=window.fetch;window.fetch=function(u,opt){if(opt&&opt.method&&String(opt.method).toUpperCase()!=="GET"){return Promise.resolve(new Response(""));}return f.apply(this,arguments);};}
}catch(e){}})();
</script>
"""


def finalize_html(soup):
    """Fix button links (they must not navigate/open a new tab) and add the watermark."""
    for a in soup.find_all("a"):
        if a.has_attr("onclick"):
            a["href"] = "javascript:void(0)"
            a.attrs.pop("target", None)
    head = soup.head or soup.body
    if head is not None and not soup.find(id="no-post-guard"):
        g = BeautifulSoup(GUARD_HTML, "html.parser")
        g.script["id"] = "no-post-guard"
        head.insert(0, g)
    if head is not None and not soup.find(id="stack-layout"):
        head.append(BeautifulSoup(LAYOUT_STYLE, "html.parser"))
    if soup.body is not None and not soup.find(id="ba-watermark"):
        soup.body.append(BeautifulSoup(WATERMARK_HTML, "html.parser"))
    return soup.prettify()


def modify_html(html, full_url):
    """
    Modifies the HTML content by appending the appropriate base URL
    to relative links for 'href' and 'src' attributes.
    """
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup.find_all(["a", "img", "link", "script"]):
        # Handle 'href' attribute for <a> and <link> tags
        if tag.has_attr("href"):
            if not tag["href"].startswith("http"):  # Only modify relative links
                tag["href"] = urljoin(DEFAULT_BASE_URL, tag["href"])

        # Handle 'src' attribute for <img> and <script> tags
        if tag.has_attr("src"):
            if not tag["src"].startswith("http"):  # Only modify relative sources
                tag["src"] = urljoin(DEFAULT_BASE_URL, tag["src"])

    return finalize_html(soup)


@bot.on(events.NewMessage(pattern=r"/codes(?: (https://u1\.oliveboard\.in/\S+))?"))
async def list_codes(event):
    """/codes  or  /codes <any Oliveboard list page link>  -> every exam code (c=) found on that page."""
    if not allowed(event):
        await notice(event, "Not allowed", reply=True)
        return
    url = event.pattern_match.group(1) or "https://u1.oliveboard.in/tests/index.php?c=tests&i=banking"
    try:
        r = await asyncio.to_thread(get_page, url)
        r.raise_for_status()
    except requests.exceptions.RequestException as e:
        await notice(event, f"Failed: {e}")
        return
    if urlparse(r.url).netloc != "u1.oliveboard.in":
        await notice(event, "Login required. Your cookies have expired. Please update AUTH_CODE with fresh cookies.")
        return
    soup = BeautifulSoup(r.text, "html.parser")
    found = {}
    for a in soup.find_all("a", href=True):
        c = parse_qs(urlparse(urljoin(url, a["href"])).query).get("c", [""])[0]
        if c and c != "tests":
            found.setdefault(c, a.get_text(" ", strip=True)[:60])
    for c in re.findall(r"[?&]c=([A-Za-z0-9_]+)", r.text):
        if c != "tests":
            found.setdefault(c, "")
    if not found:
        await notice(event, "No c= codes were found on this page. Please send another list page link: /codes <link>")
        return
    lines = ["# c= codes found on: " + url, ""]
    lines += [f"{c}   {name}".rstrip() for c, name in found.items()]
    lines += ["", "# Paste into BASE_URIS in main.py (change the first name if you want):"]
    lines += [f'    "{c}": "https://u1.oliveboard.in/exams/tests/?c={c}&testid={{test_id}}",' for c in found]
    path = f"codes_{event.id}.txt"
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    try:
        await event.respond(f"{len(found)} exam codes found.", file=path)
    finally:
        os.remove(path)


# ===== AUTO-FETCH (watch) =====
# The bot looks at every banking exam's list page at a fixed interval. A test that shows up as attempted
# is fetched and posted by itself. Turn it on with the Render variable WATCH=1 (or /watch on).
import json

SSC_EXAMS = {"cgl1", "chsl", "chsl2", "sscmts", "ntpc1", "ntpc2", "rrbalp1", "rrbalp2", "rrbgrpd"}
try:
    WATCH_SECONDS = max(30, int(os.getenv("WATCH_SECONDS", "60") or 60))   # every exam is checked this often
except ValueError:
    WATCH_SECONDS = 60
WATCH_ON = os.getenv("WATCH", "0") == "1"
try:
    WATCH_CHAT = int(os.getenv("WATCH_CHAT", "") or 0) or (sorted(ALLOWED_CHATS)[0] if ALLOWED_CHATS else OWNER_ID)
except ValueError:
    WATCH_CHAT = OWNER_ID
WATCH_FILE = "watch_state.json"
LIST_PAGES = ("https://u1.oliveboard.in/tests/?c={c}&i=banking", "https://u1.oliveboard.in/tests/?c={c}&i=1")
_watch = {"task": None, "state": None, "tries": {}, "variant": {}}


class ChatSender:
    """Stands in for a message event so send_test() can post into a chat without any command."""

    def __init__(self, chat):
        self.chat_id = chat
        self.sender_id = OWNER_ID
        self.id = 0
        self.is_channel = chat < -1000000000000

    async def respond(self, text, file=None, **kw):
        return await bot.send_message(self.chat_id, text, file=file, **kw)

    async def reply(self, text, **kw):
        return await self.respond(text, **kw)

    async def get_chat(self):
        return await bot.get_entity(self.chat_id)


def watch_targets():
    """(fetch-name, c= code) for every banking exam in BASE_URIS, one per code."""
    seen, out = set(), []
    for key, tpl in BASE_URIS.items():
        m = re.search(r"[?&]c=(\w+)", tpl)
        if key in SSC_EXAMS or not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        out.append((key, m.group(1)))
    return out


def _load_state():
    if _watch["state"] is None:
        try:
            with open(WATCH_FILE, encoding="utf-8") as f:
                _watch["state"] = {k: set(v) for k, v in json.load(f).items()}
        except Exception:
            _watch["state"] = {}
    return _watch["state"]


def _save_state():
    try:
        with open(WATCH_FILE, "w", encoding="utf-8") as f:
            json.dump({k: sorted(v) for k, v in (_watch["state"] or {}).items()}, f)
    except Exception as e:
        print("could not save watch state:", repr(e))


def scan_list_page(code):
    """Blocking. Returns ({test_id: attempted?}, 'ok') or (None, 'login'/'error') for one exam's list page."""
    order = list(LIST_PAGES)
    pref = _watch["variant"].get(code)
    if pref is not None:
        order.insert(0, order.pop(pref))
    last = "error"
    for idx_in, tpl in enumerate(order):
        r = get_page(tpl.format(c=code))
        if r is None or urlparse(r.url).netloc != "u1.oliveboard.in":
            return None, "login"
        found = {}
        for m in re.finditer(r"""(?:href|onclick|data-href|data-url|data-link)\s*=\s*["']([^"']*)["']""", r.text, re.I):
            link = m.group(1)
            t = re.search(r"[?&]testid=(\d+)", link)
            c = re.search(r"[?&]c=([A-Za-z0-9_]+)", link)
            if not t or (c and c.group(1) != code):
                continue
            done = bool(re.search(r"analysis|solution|result", link, re.I))
            found[t.group(1)] = found.get(t.group(1), False) or done
        if found:
            _watch["variant"][code] = LIST_PAGES.index(tpl)
            return found, "ok"
        last = "empty"
    return None, last


async def watch_once(sender, announce_new=True):
    """One pass over all banking exams. Returns a list of report lines."""
    state = _load_state()
    report = []
    targets = watch_targets()
    gap = max(2.0, WATCH_SECONDS / max(1, len(targets)))
    for n, (key, code) in enumerate(targets):
        try:
            found, why = await asyncio.to_thread(scan_list_page, code)
        except Exception as e:
            found, why = None, f"error: {str(e)[:50]}"
        if found is None:
            report.append(f"{key} ({code}): could not read the list page ({why})")
            if why == "login":
                report.append("LOGIN")
                break
        else:
            attempted = {t for t, d in found.items() if d}
            report.append(f"{key} ({code}): {len(found)} tests found, {len(attempted)} attempted")
            known = state.get(code)
            if known is None:                      # first look at this exam: remember, do not send old tests
                state[code] = set(attempted)
                _save_state()
            elif announce_new:
                for tid in sorted(attempted - known, key=int):
                    ok = await watch_fetch(sender, key, code, tid)
                    if ok:
                        known.add(tid)
                        _save_state()
        if n + 1 < len(targets):
            await asyncio.sleep(gap * (0.8 + 0.4 * random.random()))
    return report


async def watch_fetch(sender, key, code, tid):
    k = f"{code}:{tid}"
    _watch["tries"][k] = _watch["tries"].get(k, 0) + 1
    await post_header(sender, f"{exam_label(key)}  |  Test {tid}", pin=False)
    caption = (
        "**[🐊 Test Name: {test_name}]**\n"
        f"**[🌟 Test ID: {tid}]**\n"
        "**[🛑 Type: OFFLINE MOCK] **\n**[🗿Powered by @TOP_BANKER]**"
    )
    result = await send_test(sender, BASE_URIS[key].format(test_id=tid), caption, key, tid)
    if result == "ok":
        return True
    if _watch["tries"][k] >= 5:                     # give up quietly after 5 tries
        await bot.send_message(sender.chat_id, f"Auto-fetch: {exam_label(key)} Test {tid} could not be fetched after 5 attempts. Please run /fetch {key} {tid} manually.")
        return True
    return False


async def watch_loop():
    sender = ChatSender(WATCH_CHAT)
    while True:
        try:
            report = await watch_once(sender)
            if "LOGIN" in report:
                await bot.send_message(WATCH_CHAT, "Auto-fetch has stopped: login required. Your cookies have expired. Update AUTH_CODE and then send /watch on.")
                _watch["task"] = None
                return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("watch loop error:", repr(e))
        await asyncio.sleep(5)


def watch_start():
    if _watch["task"] is None or _watch["task"].done():
        _watch["task"] = bot.loop.create_task(watch_loop())
        return True
    return False


@bot.on(events.NewMessage(pattern=r"/watch(?: (\w+))?"))
async def watch_cmd(event):
    """/watch on | off | status | test"""
    if not allowed(event):
        await notice(event, "Not allowed", reply=True)
        return
    try:
        arg = (event.pattern_match.group(1) or "status").lower()
        if arg == "on":
            started = watch_start()
            await event.respond(f"Auto-fetch {'started' if started else 'is already running'}. All banking exams are checked every {WATCH_SECONDS} seconds. Tests that were already attempted are not sent; only newly attempted tests will be.")
        elif arg == "off":
            if _watch["task"] is not None:
                _watch["task"].cancel()
                _watch["task"] = None
            await event.respond("Auto-fetch stopped.")
        elif arg == "test":
            rep = await watch_once(ChatSender(event.chat_id), announce_new=False)
            await event.respond("Auto-fetch test (nothing was sent):\n" + "\n".join(x for x in rep if x != "LOGIN"))
        else:
            running = _watch["task"] is not None and not _watch["task"].done()
            await event.respond(f"Auto-fetch: {'running' if running else 'stopped'}. Interval: {WATCH_SECONDS} s. Exams: {len(watch_targets())}. Chat: {WATCH_CHAT}")
    finally:
        await remove_command(event)


# ===== AUTO-FETCH END =====


# ===== COMBINE START (sections + result page) =====
import base64
import json
import html as htmllib

NEGATIVE_MARK = 0.25  # wrong answer cuts this fraction of the question's marks (IBPS prelims style)

_KEY = re.compile(r"^([A-Z0-9]{32})")


def _dec(t):
    """Solution page hides text as KEY + base64 + KEY. Return the real HTML."""
    t = (t or "").strip()
    m = _KEY.match(t)
    if not m:
        return t
    k = m.group(1)
    b = t[32:]
    if b.endswith(k):
        b = b[:-32]
    try:
        return base64.b64decode(b + "=" * (-len(b) % 4)).decode("utf-8", "replace")
    except Exception:
        return t


def parse_solution(sol_html):
    """All questions, options, correct option and explanation from the solution page."""
    soup = BeautifulSoup(sol_html, "html.parser")
    items = []
    for b in soup.select(".questionssols > *"):
        parts = (b.get("id") or "").split("-")
        if len(parts) < 3 or not parts[2].isdigit():
            continue
        m = re.search(r"viewsolution\((\d+),\s*(\d+)\)", str(b))
        qb = b.select_one(".qblock")
        dr = b.select_one(".panetxt")
        sl = b.select_one(".solutiontxt")
        items.append({
            "qid": int(parts[2]),
            "kind": "single" if "singleqid" in (b.get("class") or []) else "pane",
            "q": _dec(qb.get_text()) if qb else "",
            "dir": _dec(dr.get_text()) if dr else "",
            "opts": [_dec(o.get_text()) for o in b.select(".rightopt")],
            "key": (int(m.group(2)) + 1) if m else 0,
            "sol": _dec(sl.get_text()) if sl else "",
        })
    return items


def parse_solution_sections(sol_html):
    """Section names and question counts as the solution page groups them."""
    soup = BeautifulSoup(sol_html, "html.parser")
    out = []
    for box in soup.select(".question-map > .box"):
        n = len(box.select(".map-qno"))
        if n:
            nm = box.find("b")
            out.append({"name": nm.get_text(" ", strip=True) if nm else f"Section {len(out) + 1}", "n": n})
    return out


def parse_sections(test_html):
    """Section table (name, questions, marks, minutes) from the test's instruction page."""
    soup = BeautifulSoup(test_html, "html.parser")
    body = soup.find(id="in-tab-body")
    secs = []
    if body:
        for tr in body.find_all("tr"):
            td = [x.get_text(" ", strip=True) for x in tr.find_all("td")]
            if len(td) >= 5 and td[2].isdigit():
                try:
                    secs.append({"name": td[1], "n": int(td[2]), "marks": float(td[3]), "minutes": int(float(td[4]))})
                except ValueError:
                    pass
    return secs


def _both_langs(h):
    """Show English + Hindi like the original test page does (both use class eqt)."""
    return h.replace('class="hqt" style="display:none"', 'class="eqt"').replace("class='hqt' style='display:none'", "class='eqt'")


def _opt_rows(qid, opts, pane):
    rows = []
    for j, o in enumerate(opts, 1):
        body = re.sub(r"</span>", "</span><br/>", _both_langs(o))
        rows.append(
            ('<tr class="vtop">' if pane else "<tr>")
            + f'<td><input id="radio{qid}" name="option{qid}" onclick="clearme({j})" type="radio" value="{j}"/></td>'
            + f'<td><span class="optcl" onclick="clearme({j})">{chr(96 + j)})</span></td>'
            + f'<td><span class="optcl lpad opn{qid}" onclick="clearme({j})">{body}</span></td></tr>'
        )
    return "".join(rows)


def build_part(test_html, idx, secs, shorts, items):
    """Make the test page for section idx (idx >= 1) from the solution data, same engine as section 1."""
    start = sum(s["n"] for s in secs[:idx])
    mine = items[start:start + secs[idx]["n"]]
    sec = secs[idx]
    raw = test_html

    def sub1(pattern, repl):
        nonlocal raw
        new, n = re.subn(pattern, lambda m: repl, raw, count=1)
        if n != 1:
            raise ValueError("test page format changed: " + pattern)
        raw = new

    sub1(r"totalTime\s*=\s*'\d*'", f"totalTime='{sec['minutes'] * 60}'")
    sub1(r"timeTotal\s*=\s*'[^']*'", f"timeTotal='{sec['minutes']} Minutes'")
    def only_one(pattern, repl):
        nonlocal raw
        seen = []

        def f(m):
            seen.append(1)
            return repl if len(seen) == 1 else ""

        raw = re.sub(pattern, f, raw)
        if not seen:
            raise ValueError("test page format changed: " + pattern)

    only_one(r"secList\.push\(\s*(['\"])[^'\"]*\1\s*\)\s*;?", "secList.push(" + json.dumps(sec["name"]) + ");")
    only_one(r"secTracker\.push\(\s*['\"]\d*['\"]\s*\)\s*;?", f"secTracker.push('{sec['n']}');")
    only_one(r"secShortList\.push\(\s*(['\"])[^'\"]*\1\s*\)\s*;?", "secShortList.push(" + json.dumps(shorts[idx] if idx < len(shorts) else sec["name"][:2]) + ");")
    sub1(r"firstQid\s*=\s*\d+", f"firstQid={mine[0]['qid']}")
    sub1(r"\bnq\s*=\s*\d+", f"nq={len(mine)}")

    soup = BeautifulSoup(raw, "html.parser")
    pane = soup.find(id="question-inner-pane")
    for c in list(pane.find_all(recursive=False)):
        if c.name != "script":
            c.decompose()
    chunks = []
    for it in mine:
        qid = it["qid"]
        q = _both_langs(it["q"])
        if it["kind"] == "single":
            chunks.append(
                '<div class="question-outer-div">'
                f'<table id="myquestion{qid}" name="myquestion{qid}" style="display:none"><tbody>'
                f'<tr><td id="question-box">{q}</td></tr>'
                f'<tr><td><table cellpadding="0" cellspacing="0" class="answer-outer-div opts-table" id="myanswer{qid}" name="myanswer{qid}" style="display:none;">'
                f'{_opt_rows(qid, it["opts"], False)}</table></td></tr></tbody></table></div>'
            )
        else:
            chunks.append(
                f'<div class="leftpane" id="leftpane{qid}" style="display:none"><table><tbody><tr><td id="pane-direction-box">{_both_langs(it["dir"])}</td></tr></tbody></table></div>'
                f'<div class="rightpane" id="rightpane{qid}" style="display:none"><table><tbody>'
                f'<tr><td id="pane-question-box">{q}</td></tr>'
                f'<tr><td><table cellpadding="0" cellspacing="0" class="opts-table" id="rightpane-answer{qid}">{_opt_rows(qid, it["opts"], True)}</table></td></tr>'
                "</tbody></table></div>"
            )
    pane.append(BeautifulSoup("".join(chunks), "html.parser"))

    ql = soup.find(id="question-list-onbutton")
    if ql is not None:
        ql.clear()
        lst = "".join(
            f'Qno {n}) <span class="qlistl">{_both_langs(it["dir"]) if it["kind"] == "pane" else ""}{_both_langs(it["q"])}</span><br/><hr/>'
            for n, it in enumerate(mine, 1)
        )
        ql.append(BeautifulSoup(lst, "html.parser"))
    return str(soup)


_WRAP_CSS = r"""
html,body{margin:0;height:100%;background:#fff;font-family:Arial,Helvetica,sans-serif}
#f{position:fixed;left:0;top:0;width:100%;height:100%;border:0;background:#fff}
#res{display:none;max-width:900px;margin:0 auto;padding:14px 12px 60px;color:#1b2a3a}
#res h1{font-size:19px;margin:6px 0 2px}#res .sub{color:#5a6b7d;font-size:13px;margin-bottom:12px}
.cards{display:flex;flex-wrap:wrap;gap:10px;margin:10px 0 16px}
.card{flex:1 1 140px;background:#fff;border-radius:12px;padding:12px 14px;box-shadow:0 1px 4px rgba(20,50,90,.15)}
.card b{display:block;font-size:22px;margin-top:2px}.card span{font-size:12px;color:#5a6b7d}
.c-ok b{color:#12803c}.c-bad b{color:#c62828}.c-na b{color:#6b7785}.c-sc b{color:#1a56c9}
table.st{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;font-size:13px;box-shadow:0 1px 4px rgba(20,50,90,.15)}
table.st th{background:#1a56c9;color:#fff;padding:8px 6px;text-align:center}table.st td{padding:8px 6px;text-align:center;border-top:1px solid #e3e9f1}
table.st td:first-child,table.st th:first-child{text-align:left;padding-left:10px}
.flt{display:flex;gap:8px;flex-wrap:wrap;margin:18px 0 10px}
.flt button{border:1px solid #c5d1e0;background:#fff;border-radius:20px;padding:7px 14px;font-size:13px;color:#1b2a3a}
.flt button.on{background:#1a56c9;border-color:#1a56c9;color:#fff}
.it{background:#fff;border-radius:12px;padding:12px 14px;margin:10px 0;box-shadow:0 1px 4px rgba(20,50,90,.15);border-left:5px solid #9aa7b5;overflow-x:auto}
.it.c{border-left-color:#12803c}.it.w{border-left-color:#c62828}
.ih{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:13px;margin-bottom:6px}
.chip{border-radius:10px;padding:2px 9px;font-size:12px;color:#fff;background:#6b7785}.c .chip{background:#12803c}.w .chip{background:#c62828}
.meta{color:#5a6b7d;font-size:12px}.iq{font-size:15px;line-height:1.5;margin:6px 0}
.op{border:1px solid #d5deea;border-radius:8px;padding:7px 10px;margin:5px 0;font-size:14px}
.op.ok{border-color:#12803c;background:#e8f6ee}.op.bad{border-color:#c62828;background:#fdeaea}
.op .tg{float:right;font-size:11px;font-weight:bold}.op.ok .tg{color:#12803c}.op.bad .tg{color:#c62828}
details{margin:6px 0}summary{cursor:pointer;color:#1a56c9;font-size:13px}
.sol,.dirb{font-size:14px;line-height:1.5;margin-top:6px;overflow-x:auto}.sol img,.dirb img,.iq img{max-width:100%;height:auto}
.btns{margin-top:18px}.btns button{border:0;background:#1a56c9;color:#fff;border-radius:8px;padding:10px 16px;font-size:14px}
#wm{position:fixed;inset:0;z-index:5;pointer-events:none;display:none;align-items:center;justify-content:center;overflow:hidden}
#wm span{font-weight:800;font-size:9vw;letter-spacing:.05em;white-space:nowrap;color:rgba(0,0,0,.06);transform:rotate(-30deg)}
"""

_WRAP_JS = r"""
(function(){
var PARTS=__PARTS__, DATA=__DATA__, results=[];
var F=document.getElementById('f'), R=document.getElementById('res');
function secs(t){var p=String(t).split(':');return (+p[0]||0)*3600+(+p[1]||0)*60+(+p[2]||0);}
function fmt(s){s=Math.round(s);var m=Math.floor(s/60),x=s%60;return (m<10?'0':'')+m+':'+(x<10?'0':'')+x;}
function f2(n){return (Math.round(n*100)/100).toFixed(2);}
function load(i){F.onload=function(){try{patch(F.contentWindow,i);}catch(e){}};F.srcdoc=PARTS[i];}
function patch(w,i){
  w.onbeforeunload=null;
  w.pauseTest=function(){};
  try{w.$.post=function(){};w.$.ajax=function(){};}catch(e){}
  w.sendData=function(){
    if(w.__done)return; w.__done=true;
    collect(w,i);
    if(i+1<PARTS.length){load(i+1);}else{show();}
  };
}
function collect(w,i){
  var ans={},tm={};
  try{w.clearInterval(w.intId);}catch(e){}
  try{
    var d=w.hourt+":"+w.minst+":"+w.secst;
    if(w.questionIdent&&d!=w.myDatep){w.resp[w.questionIdent].t.push({st:w.myDatep,end:d});}
  }catch(e){}
  for(var ip=1;ip<=w.nq;ip++){
    var q=ip+w.firstQid-1,tt=0,a=0,els=w.document.getElementsByName('option'+q);
    if(els.length){for(var k=0;k<els.length;k++){if(els[k].checked){a=parseInt(els[k].value,10);break;}}}
    else if(w.quesAnswer[ip]){a=parseInt(w.quesAnswer[ip],10);}
    ans[q]=a||0;
    try{(w.resp[q].t||[]).forEach(function(s){var x=secs(s.st)-secs(s.end);if(x>0)tt+=x;});}catch(e){}
    tm[q]=tt;
  }
  results[i]={ans:ans,time:tm};
}
function showBasic(){
  F.style.display='none';R.style.display='block';document.getElementById('wm').style.display='flex';
  document.body.style.background='#f3f6fb';window.scrollTo(0,0);
  var S=DATA.secs,ans={},tm={},k;
  results.forEach(function(r){for(k in r.ans)ans[k]=r.ans[k];for(k in r.time)tm[k]=r.time[k];});
  var qs=Object.keys(ans).map(Number).sort(function(a,b){return a-b;}),pos=0,tot=0,att=0,tt=0,rows='';
  S.forEach(function(s){
    var a=0,t=0,part=qs.slice(pos,pos+s.n);pos+=s.n;
    part.forEach(function(q){if(ans[q])a++;t+=tm[q]||0;});
    tot+=s.n;att+=a;tt+=t;
    rows+='<tr><td>'+s.name+'</td><td>'+s.n+'</td><td>'+a+'</td><td>'+(s.n-a)+'</td><td>'+fmt(t)+'</td></tr>';
  });
  R.innerHTML='<h1>'+DATA.title+'</h1><div class="sub">Test summary</div><div class="cards">'+
   '<div class="card c-sc"><span>Attempted</span><b>'+att+' / '+tot+'</b></div>'+
   '<div class="card c-na"><span>Unattempted</span><b>'+(tot-att)+'</b></div>'+
   '<div class="card"><span>Time spent</span><b>'+fmt(tt)+'</b></div></div>'+
   '<table class="st"><tr><th>Section</th><th>Questions</th><th>Attempted</th><th>Skipped</th><th>Time</th></tr>'+rows+'</table>'+
   '<p class="sub" style="margin-top:14px">Correct answers and solutions are not available yet, so no score could be calculated. Attempt this test once on Oliveboard and request it from the bot again to get the full result page.</p>'+
   '<div class="btns"><button onclick="location.reload()">Retake test</button></div>';
}
function show(){
  if(!DATA.items.length){showBasic();return;}
  F.style.display='none';R.style.display='block';document.getElementById('wm').style.display='flex';
  document.body.style.background='#f3f6fb';window.scrollTo(0,0);
  var ans={},tm={};
  results.forEach(function(r){for(var k in r.ans)ans[k]=r.ans[k];for(var k2 in r.time)tm[k2]=r.time[k2];});
  var S=DATA.secs,sr=S.map(function(s){return {name:s.name,n:s.n,max:s.marks,c:0,w:0,u:0,sc:0,t:0};});
  var T={c:0,w:0,u:0,sc:0,max:0,t:0},no=[];
  DATA.items.forEach(function(it){
    var s=S[it.s],per=s.marks/s.n,a=ans[it.qid]||0,st=(!a||!it.key)?'u':(a===it.key?'c':'w'),r=sr[it.s];
    it.st=st;it.a=a;it.t=tm[it.qid]||0;no[it.s]=(no[it.s]||0)+1;it.no=no[it.s];
    if(st==='c'){r.c++;r.sc+=per;}else if(st==='w'){r.w++;r.sc-=per*DATA.neg;}else{r.u++;}
    r.t+=it.t;
  });
  sr.forEach(function(r){T.c+=r.c;T.w+=r.w;T.u+=r.u;T.sc+=r.sc;T.max+=r.max;T.t+=r.t;});
  var att=T.c+T.w,acc=att?(T.c/att*100):0;
  var h='<h1>'+DATA.title+'</h1><div class="sub">Result</div><div class="cards">'+
   '<div class="card c-sc"><span>Score</span><b>'+f2(T.sc)+' / '+T.max+'</b></div>'+
   '<div class="card c-sc"><span>Accuracy</span><b>'+f2(acc)+'%</b></div>'+
   '<div class="card c-ok"><span>Correct</span><b>'+T.c+'</b></div>'+
   '<div class="card c-bad"><span>Wrong</span><b>'+T.w+'</b></div>'+
   '<div class="card c-na"><span>Unattempted</span><b>'+T.u+'</b></div>'+
   '<div class="card"><span>Time spent</span><b>'+fmt(T.t)+'</b></div></div>'+
   '<table class="st"><tr><th>Section</th><th>Score</th><th>Right</th><th>Wrong</th><th>Skipped</th><th>Time</th></tr>';
  sr.forEach(function(r){h+='<tr><td>'+r.name+'</td><td>'+f2(r.sc)+'/'+r.max+'</td><td>'+r.c+'</td><td>'+r.w+'</td><td>'+r.u+'</td><td>'+fmt(r.t)+'</td></tr>';});
  h+='</table><div class="flt"><button class="on" data-f="all">All</button><button data-f="w">Wrong</button><button data-f="u">Unattempted</button><button data-f="c">Correct</button></div><div id="list">';
  var L='ABCDEFGH',lastDir=-2;
  DATA.items.forEach(function(it){
    h+='<div class="it '+it.st+'" data-st="'+it.st+'"><div class="ih"><b>Q'+it.no+'</b><span class="chip">'+(!it.key?'No key':it.st==='c'?'Correct':it.st==='w'?'Wrong':'Skipped')+'</span><span class="meta">'+S[it.s].name+' &middot; '+fmt(it.t)+'</span></div>';
    if(it.d>=0){h+='<details'+(it.d!==lastDir?' open':'')+'><summary>Directions</summary><div class="dirb">'+DATA.dirs[it.d]+'</div></details>';}
    lastDir=it.d;
    h+='<div class="iq">'+it.q+'</div>';
    it.opts.forEach(function(o,j){
      var n=j+1,cls=n===it.key?'ok':(n===it.a?'bad':''),tg=n===it.key?'Correct answer':(n===it.a?'Your answer':'');
      if(n===it.key&&n===it.a)tg='Your answer (correct)';
      h+='<div class="op '+cls+'"><span class="tg">'+tg+'</span><b>'+L[j]+'.</b> '+o+'</div>';
    });
    h+='<details><summary>Solution</summary><div class="sol">'+it.sol+'</div></details></div>';
  });
  h+='</div><div class="btns"><button onclick="location.reload()">Retake test</button></div>';
  R.innerHTML=h;
  var bs=R.querySelectorAll('.flt button');
  Array.prototype.forEach.call(bs,function(b){b.onclick=function(){
    Array.prototype.forEach.call(bs,function(x){x.className=(x===b)?'on':'';});
    var f=b.getAttribute('data-f');
    Array.prototype.forEach.call(R.querySelectorAll('.it'),function(e){e.style.display=(f==='all'||e.getAttribute('data-st')===f)?'':'none';});
  };});
}
window.__showResult=show;
load(0);
})();
"""


def build_combined(part1_page, sol_html, url):
    """One HTML file: section 1 (original page) -> section 2 ... -> result page. Works offline."""
    table = parse_sections(part1_page)
    items = parse_solution(sol_html)
    ssecs = parse_solution_sections(sol_html)
    ttm = re.search(r"totalTime\s*=\s*'(\d+)'", part1_page)
    base_min = (int(ttm.group(1)) // 60) if ttm else 0
    if ssecs and sum(x["n"] for x in ssecs) == len(items):
        secs = []
        for i, x in enumerate(ssecs):
            t = table[i] if i < len(table) and table[i]["n"] == x["n"] else None
            secs.append({"name": x["name"], "n": x["n"], "marks": t["marks"] if t else float(x["n"]),"minutes": t["minutes"] if t else 0})
        for x in secs:
            if not x["minutes"]:
                x["minutes"] = max(1, round(base_min * x["n"] / secs[0]["n"])) if base_min else max(1, x["n"] // 2)
    else:
        secs = table
        if not secs:
            nqm = re.search(r"\bnq\s*=\s*(\d+)", part1_page)
            if nqm:
                n = int(nqm.group(1))
                secs = [{"name": "Section 1", "n": n, "marks": float(n), "minutes": base_min}]
    if not secs or len(items) != sum(x["n"] for x in secs):
        raise ValueError(
            f"the solution page has {len(items)} questions but the test table lists {sum(x['n'] for x in secs)} "
            f"(sections: {', '.join(x['name'] + '=' + str(x['n']) for x in secs) or 'none'})"
        )
    sm = re.search(r"ssnames\s*=\s*(\[[^\]]*\])", sol_html)
    try:
        shorts = json.loads(sm.group(1)) if sm else []
    except ValueError:
        shorts = []
    tm = re.search(r"testQpid\s*=\s*'([^']*)'", part1_page)
    title = tm.group(1) if tm and tm.group(1) else "Mock Test"

    fq = re.search(r"firstQid\s*=\s*(\d+)", part1_page)
    nqm2 = re.search(r"\bnq\s*=\s*(\d+)", part1_page)
    is_first = bool(fq and nqm2 and int(fq.group(1)) == items[0]["qid"] and int(nqm2.group(1)) == secs[0]["n"])
    if is_first:
        pages = [modify_html(part1_page, url)]
    else:
        pages = [modify_html(build_part(part1_page, 0, secs, shorts, items), url)]
    for i in range(1, len(secs)):
        pages.append(modify_html(build_part(part1_page, i, secs, shorts, items), url))

    dirs, data_items, pos = [], [], 0
    for si, s in enumerate(secs):
        for it in items[pos:pos + s["n"]]:
            d = -1
            if it["kind"] == "pane" and it["dir"]:
                if it["dir"] in dirs:
                    d = dirs.index(it["dir"])
                else:
                    dirs.append(it["dir"])
                    d = len(dirs) - 1
            data_items.append({"qid": it["qid"], "s": si, "q": it["q"], "opts": it["opts"], "key": it["key"], "sol": it["sol"], "d": d})
        pos += s["n"]
    data = {"title": htmllib.escape(title), "neg": NEGATIVE_MARK, "secs": secs, "dirs": dirs, "items": data_items}
    return _wrap(pages, data, title)


def _wrap(pages, data, title):
    def js(o):
        return json.dumps(o, ensure_ascii=True).replace("</", "<\\/")

    script = _WRAP_JS.replace("__PARTS__", js(pages)).replace("__DATA__", js(data))
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><title>' + htmllib.escape(title) + "</title>"
        "<style>" + _WRAP_CSS + "</style></head><body>"
        '<iframe id="f" allowfullscreen></iframe><div id="res"></div>'
        '<div id="wm"><span>' + WATERMARK_TEXT + "</span></div>"
        "<script>" + script + "</script></body></html>"
    )


def build_basic(part1_page, url):
    """No solution available yet: offline file with the questions only (no answer key)."""
    table = parse_sections(part1_page)
    nqm = re.search(r"\bnq\s*=\s*(\d+)", part1_page)
    ttm = re.search(r"totalTime\s*=\s*'(\d+)'", part1_page)
    n = int(nqm.group(1)) if nqm else 0
    names = [m[1] for m in re.findall(r"secList\.push\(\s*(['\"])([^'\"]*)\1", part1_page)]
    counts = [int(c) for c in re.findall(r"secTracker\.push\(\s*['\"](\d+)['\"]", part1_page)]
    if names and len(names) == len(counts) and sum(counts) == n:
        secs = []
        for i, (nm, c) in enumerate(zip(names, counts)):
            t = table[i] if i < len(table) and table[i]["n"] == c else None
            secs.append({"name": nm, "n": c, "marks": t["marks"] if t else float(c), "minutes": t["minutes"] if t else 0})
    elif table and table[0]["n"] == n:
        secs = [table[0]]
    else:
        secs = [{"name": "Section 1", "n": n, "marks": float(n), "minutes": (int(ttm.group(1)) // 60) if ttm else 0}]
    tm = re.search(r"testQpid\s*=\s*'([^']*)'", part1_page)
    title = tm.group(1) if tm and tm.group(1) else "Mock Test"
    data = {"title": htmllib.escape(title), "neg": NEGATIVE_MARK, "secs": secs, "dirs": [], "items": []}
    return _wrap([modify_html(part1_page, url)], data, title)


def solution_urls(url):
    """Solution page addresses to try, best first. Tests whose own address carries os=1 (combined.php, nocw.php,
    ntpc, rrbalp...) keep os=1 in the solution address."""
    q = parse_qs(urlparse(url).query)
    c = q.get("c", [""])[0]
    t = q.get("testid", [""])[0]
    if not c or not t:
        return []
    os1 = q.get("os", [""])[0] == "1"
    if not os1:
        for tpl in BASE_URIS.values():
            if re.search(r"[?&]c=" + re.escape(c) + r"(&|$)", tpl) and "os=1" in tpl:
                os1 = True
                break
    base = "https://u1.oliveboard.in/exams/solution/index3.php"
    out = []
    if os1:
        out += [f"{base}?c={c}&os=1&testid={t}&from=test", f"{base}?c={c}&os=1&testid={t}"]
    out += [f"{base}?c={c}&testid={t}&from=test", f"{base}?c={c}&testid={t}"]
    return out


def solution_url(url):
    urls = solution_urls(url)
    return urls[0] if urls else None


def make_combined(part1_page, url):
    """Blocking: fetch the solution page and build the combined file. None if it is not available."""
    su = solution_url(url)
    if not su:
        return None
    r = get_page(su)
    if urlparse(r.url).netloc != "u1.oliveboard.in" or "questionssols" not in r.text:
        return None
    return build_combined(part1_page, r.text, url)
# ===== COMBINE END =====


# Tiny web server so Render's free Web Service sees an open port
app = Flask(__name__)


@app.route("/")
def home():
    return "ok"


def run_web():
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))


Thread(target=run_web, daemon=True).start()

# Run the bot
if WATCH_ON:
    watch_start()
print("Bot started...")
bot.run_until_disconnected()

# Copyright github.com/devgaganin
# no part of this code/edits is allowed to use for commercial / sale purposes
