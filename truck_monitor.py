"""
Truck Monitor - finds half-ton (1500-class) 4x4 pickups under budget
and emails new listings. Built to run in GitHub Actions next to the
golf cart monitor, using the same email secrets.

Areas: NW Wisconsin (home, zip 54868), Duluth, Twin Cities, and central Florida
(Ocala to Sarasota, east to Daytona and the Space Coast).
"""
import os
import re
import json
import logging
import smtplib
from urllib.parse import quote_plus
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from playwright.sync_api import sync_playwright

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# ----------------------------------------------------------------------
# Settings - change these to tune the search
# ----------------------------------------------------------------------
MAX_PRICE = 10000          # top of budget
MIN_PRICE = 3000           # skips parts, $1 placeholders, and dealer "down payment" prices
NEWEST_YEAR = 2015         # a 4x4 half-ton newer than this "under $10k" is almost always
                           # a dealer showing the down payment, not the real price
MAX_MILES = 220000         # only skips a listing when the miles are shown and higher

# Craigslist sites to search: (label, subdomain)
CRAIGSLIST_SITES = [
    ("NW Wisconsin", "northernwi"),
    ("Eau Claire", "eauclaire"),
    ("Duluth", "duluth"),
    ("Twin Cities", "minneapolis"),
    # Florida: Ocala south to Sarasota, and east to the Atlantic coast
    ("Ocala", "ocala"),
    ("Daytona", "daytona"),
    ("Orlando", "orlando"),
    ("Space Coast", "spacecoast"),
    ("Lakeland", "lakeland"),
    ("Tampa", "tampa"),
    ("Sarasota", "sarasota"),
]

# Facebook is OFF unless ENABLE_FACEBOOK=1 (same switch as the golf cart monitor).
ENABLE_FACEBOOK = os.environ.get("ENABLE_FACEBOOK", "0") == "1"
FB_QUERIES = ["silverado 1500 4x4", "sierra 1500 4x4", "ram 1500 4x4", "tundra 4x4", "titan 4x4"]
FB_EXPIRED_MARKER = "__FACEBOOK_EXPIRED_NOTIFIED__"
# Labels Facebook puts on cards that are not the truck's name
FB_BADGES = ("just listed", "partner listing", "sponsored", "price dropped", "new listing",
             "pending", "sold", "shipping available", "free shipping")
FACEBOOK_SITES = [
    ("Eau Claire", "eauclaire"),
    ("Duluth", "duluth"),
    ("Twin Cities", "minneapolis"),
    ("Ocala", "ocala"),
    ("Orlando", "orlando"),
    ("Tampa", "tampa"),
    ("Sarasota", "sarasota"),
]

# Half-ton (1500-class) pickups that are not Fords.
# Each entry: words to look for in the title (whole words, any one matches).
MODELS = {
    "Chevy Silverado 1500": ["silverado"],
    "GMC Sierra 1500":      ["sierra"],
    "Ram 1500":             ["ram"],          # Dodge Ram 1500 and the newer Ram 1500
    "Toyota Tundra":        ["tundra"],       # Toyota's half-ton
    "Nissan Titan":         ["titan"],        # Nissan's half-ton (skips the Titan XD below)
}
MODEL_RES = {m: re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b")
             for m, words in MODELS.items()}

# One Craigslist search covers every model using its "|" (OR) syntax.
CRAIGSLIST_QUERY = "silverado|sierra|ram|tundra|titan"

FOUR_BY_FOUR_WORDS = ["4x4", "4wd", "4 wd", "4-wd", "4 x 4", "four wheel", "4wheel", "awd", "trd off"]

# Whole words/phrases only, so "ford" won't block "affordable"
# and "new tires" or "4 door" listings still come through.
EXCLUDE_WORDS = [
    # parts and accessories
    "parts", "parting out", "part out", "tailgate", "bumper", "topper", "tonneau",
    "bed cover", "rims only", "wheels only", "engine only", "motor only",
    "transfer case", "grille",
    # not for sale / not a truck
    "wanted", "wtb", "looking for", "iso", "for rent", "camper",
    "colorado springs",
    # no Fords
    "ford", "f150", "f-150", "f 150",
    # heavier than a 1500, or not a pickup
    "2500", "3500", "1500hd", "1500 hd", "2500hd", "3500hd", "hd", "heavy duty",
    "titan xd", "xd", "promaster", "dually",
    # 2-wheel drive (it has to be a 4x4)
    "2wd", "2 wd", "4x2", "rwd", "2wd only",
    "sierra vista", "sierra madre",
    # trouble titles
    "salvage", "rebuilt title", "no title", "flood",
    # dealer financing ads (the price shown is a down payment)
    "down payment", "cash down", "money down", "nothing down", "zero down", "per month", "mo", "monthly", "financing",
    "finance", "approved", "bad credit", "no credit", "buy here pay here", "bhph",
    "everyone rides", "credit",
]
EXCLUDE_RE = re.compile(r"\b(" + "|".join(re.escape(w) for w in EXCLUDE_WORDS) + r")\b")

FLORIDA_AREAS = ("Ocala", "Daytona", "Orlando", "Space Coast", "Lakeland", "Tampa", "Sarasota")

SEEN_FILE = "seen_trucks.json"
SENDER_EMAIL = os.environ.get("SENDER_EMAIL", "")
SENDER_PASSWORD = os.environ.get("SENDER_PASSWORD", "")
RECIPIENT_EMAIL = os.environ.get("RECIPIENT_EMAIL", "")
FB_C_USER = os.environ.get("FB_C_USER", "")
FB_XS = os.environ.get("FB_XS", "")

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


# ----------------------------------------------------------------------
# Seen-listing tracking
# ----------------------------------------------------------------------
def load_seen():
    if os.path.exists(SEEN_FILE):
        try:
            with open(SEEN_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            logging.warning(f"Could not load {SEEN_FILE}: {e}")
    return []


def save_seen(seen):
    try:
        with open(SEEN_FILE, "w") as f:
            json.dump(seen, f, indent=2)
    except Exception as e:
        logging.error(f"Failed to save {SEEN_FILE}: {e}")


def listing_id(url):
    """Use the URL without tracking bits so the same truck isn't sent twice."""
    return url.split("?")[0].split("#")[0].rstrip("/")


# ----------------------------------------------------------------------
# Reading and filtering a listing
# ----------------------------------------------------------------------
def find_model(text):
    t = text.lower()
    for model, pattern in MODEL_RES.items():
        if pattern.search(t):
            return model
    return None


def mentions_4x4(text):
    t = text.lower()
    return any(w in t for w in FOUR_BY_FOUR_WORDS)


def has_excluded_word(text):
    t = text.lower()
    # "$2,500 down" style dealer ads
    if re.search(r"\$\s?[\d,]+\s*(down|dn)\b", t):
        return True
    return bool(EXCLUDE_RE.search(t))


def parse_price(text):
    m = re.search(r"\$\s?([\d,]{3,7})", text)
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", ""))
    except ValueError:
        return None


def parse_miles(text):
    t = text.lower().replace(",", "")
    m = re.search(r"(\d{2,3}(?:\.\d)?)\s?k\s?(?:mi|miles)\b", t)
    if m:
        return int(float(m.group(1)) * 1000)
    m = re.search(r"(\d{4,6})\s?(?:mi|miles)\b", t)
    if m:
        return int(m.group(1))
    return None


def parse_year(text):
    no_prices = re.sub(r"\$\s?[\d,]+", " ", text)   # so "$2,015" isn't read as a year
    m = re.search(r"\b(19[89]\d|20[0-3]\d)\b", no_prices)
    return int(m.group(1)) if m else None


def check_listing(text, drivetrain_known_4x4):
    """Return (ok, reason, details). Logs why things are skipped to help tuning."""
    model = find_model(text)
    if not model:
        return False, "not a target model", {}
    if has_excluded_word(text):
        return False, "excluded word", {}
    if not (drivetrain_known_4x4 or mentions_4x4(text)):
        return False, "no 4x4", {}
    price = parse_price(text)
    if price is None:
        return False, "no price", {}
    if price > MAX_PRICE or price < MIN_PRICE:
        return False, f"price ${price:,}", {}
    miles = parse_miles(text)
    if miles and miles > MAX_MILES:
        return False, f"{miles:,} miles", {}
    year = parse_year(text)
    if year and year > NEWEST_YEAR:
        return False, f"{year} too new for the price (likely dealer down payment)", {}
    return True, "ok", {"model": model, "price": price, "miles": miles, "year": year,
                        "4x4_in_title": mentions_4x4(text)}


# ----------------------------------------------------------------------
# Craigslist
# ----------------------------------------------------------------------
def craigslist_url(subdomain, only_4x4):
    url = (f"https://{subdomain}.craigslist.org/search/cta"
           f"?query={quote_plus(CRAIGSLIST_QUERY)}"
           f"&min_price={MIN_PRICE}&max_price={MAX_PRICE}")
    if only_4x4:
        url += "&auto_drivetrain=3"   # Craigslist's 4wd drivetrain filter
    return url


def scrape_craigslist(page, label, subdomain):
    """Two passes: one where the seller set drivetrain = 4wd, one where they
    didn't but the title says 4x4."""
    found = []
    for only_4x4 in (True, False):
        url = craigslist_url(subdomain, only_4x4)
        logging.info(f"Craigslist {label} ({'4wd filter' if only_4x4 else 'title must say 4x4'})...")
        try:
            page.goto(url, wait_until="networkidle", timeout=30000)
            cards = page.query_selector_all(
                ".result-node, .cl-static-search-result, li.cl-search-result, .gallery-card")
            logging.info(f"  {len(cards)} raw results")
            for card in cards:
                text = card.inner_text().strip()
                if not text:
                    continue
                link = card.query_selector("a")
                href = link.get_attribute("href") if link else None
                if not href:
                    continue
                if href.startswith("/"):
                    href = f"https://{subdomain}.craigslist.org{href}"
                ok, reason, info = check_listing(text, drivetrain_known_4x4=only_4x4)
                lines = [l.strip() for l in text.splitlines() if l.strip()]
                title = lines[0] if lines else "Truck listing"
                if ok:
                    found.append({"title": title, "url": href,
                                  "source": f"Craigslist ({label})", **info})
                else:
                    logging.debug(f"  skip [{reason}]: {title}")
        except Exception as e:
            logging.error(f"Error on Craigslist {label}: {e}")
    return found


# ----------------------------------------------------------------------
# Facebook Marketplace (optional, same approach as golf cart monitor)
# ----------------------------------------------------------------------
def scrape_facebook(page, label, city):
    """Returns (found, status). status is "ok", "expired" or "error"."""
    found = []
    status = "ok"
    for query in FB_QUERIES:
        url = (f"https://www.facebook.com/marketplace/{city}/search"
               f"?query={quote_plus(query)}&minPrice={MIN_PRICE}&maxPrice={MAX_PRICE}")
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            if "login" in page.url or "checkpoint" in page.url:
                logging.error(f"Facebook login expired or blocked ({page.url}).")
                page.screenshot(path="facebook_truck_debug.png")
                return found, "expired"
            page.evaluate("window.scrollBy(0, 1500)")
            page.wait_for_timeout(2000)
            cards = page.query_selector_all("a[href*='/marketplace/item/']")
            logging.info(f"Facebook {label} '{query}': {len(cards)} raw results")
            for card in cards:
                text = card.inner_text().strip()
                href = card.get_attribute("href") or ""
                if not text or not href:
                    continue
                full = f"https://www.facebook.com{href}" if href.startswith("/") else href
                # Search already asked for 4x4, so the title doesn't have to say it.
                ok, reason, info = check_listing(text, drivetrain_known_4x4=True)
                if ok:
                    found.append({"title": facebook_title(text), "url": listing_id(full),
                                  "source": f"Facebook ({label})", **info})
            page.wait_for_timeout(2500)   # go easy so the account isn't flagged
        except Exception as e:
            logging.error(f"Error on Facebook {label}: {e}")
            status = "error"
    return found, status


def facebook_title(text):
    """Pick the line that names the truck, skipping prices and badges like "Just listed"."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    for line in lines:
        if line.startswith("$") or line.lower() in FB_BADGES:
            continue
        if find_model(line):
            return line
    for line in lines:
        if not line.startswith("$") and line.lower() not in FB_BADGES:
            return line
    return "Truck listing"


def send_facebook_expired_email():
    body = (
        "The test Facebook account's login has expired or Facebook blocked it, so the truck\n"
        "monitor is only checking Craigslist for now.\n\n"
        "To fix it:\n"
        "1. Open a private/incognito window and log in to the test Facebook account.\n"
        "   (If Facebook asks you to confirm it's you, do that first.)\n"
        "2. Press F12 > Application tab > Cookies > https://www.facebook.com\n"
        "3. Copy the values of c_user and xs.\n"
        "4. On GitHub: Land-Monitor > Settings > Secrets and variables > Actions,\n"
        "   update FB_C_USER and FB_XS with those values.\n"
        "5. Close the private window WITHOUT clicking Log Out (logging out kills the cookie).\n\n"
        "You won't get this email again until it has worked and then expired again."
    )
    return send_email("Truck Monitor: Facebook login expired", body)


# ----------------------------------------------------------------------
# Email
# ----------------------------------------------------------------------
def send_email(subject, body):
    if not SENDER_EMAIL or not SENDER_PASSWORD or not RECIPIENT_EMAIL:
        logging.warning("Email settings missing; printing alert instead.\n" + body)
        return False
    msg = MIMEMultipart()
    msg["From"] = SENDER_EMAIL
    msg["To"] = RECIPIENT_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))
    try:
        server = smtplib.SMTP("smtp.gmail.com", 587)
        server.starttls()
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        server.sendmail(SENDER_EMAIL, RECIPIENT_EMAIL, msg.as_string())
        server.quit()
        logging.info(f"Email sent to {RECIPIENT_EMAIL}.")
        return True
    except Exception as e:
        logging.error(f"Failed to send email: {e}")
        return False


def format_alert(items):
    items = sorted(items, key=lambda i: i["price"])
    body = f"{len(items)} new half-ton 4x4 pickup(s) at ${MAX_PRICE:,} or less, cheapest first:\n\n"
    for i in items:
        miles = f"{i['miles']:,} mi" if i.get("miles") else "miles not shown"
        florida = "  (Florida truck - likely less rust)" if any(
            s in i["source"] for s in FLORIDA_AREAS) else ""
        check = "" if i.get("4x4_in_title") or i["source"].startswith("Craigslist") else \
            "  ** 4x4 not shown in title - check listing **"
        body += (f"- ${i['price']:,} | {i['model']} | {miles}{florida}{check}\n"
                 f"  {i['title']}\n"
                 f"  {i['source']}\n"
                 f"  {i['url']}\n\n")
    body += ("Rust check reminder: for a salt-road daily driver, look under the truck at the "
             "frame, rear leaf-spring mounts, rocker panels, brake lines, cab corners and rear "
             "wheel wells "
             "before anything else.\n")
    return body


# ----------------------------------------------------------------------
def main():
    seen = load_seen()
    found = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT)
        if ENABLE_FACEBOOK and FB_C_USER and FB_XS:
            context.add_cookies([
                {"name": "c_user", "value": FB_C_USER, "domain": ".facebook.com", "path": "/"},
                {"name": "xs", "value": FB_XS, "domain": ".facebook.com", "path": "/"},
            ])
        page = context.new_page()

        for label, sub in CRAIGSLIST_SITES:
            found.extend(scrape_craigslist(page, label, sub))

        fb_status = None
        if ENABLE_FACEBOOK and not (FB_C_USER and FB_XS):
            logging.warning("ENABLE_FACEBOOK is on but FB_C_USER / FB_XS secrets are empty.")
        elif ENABLE_FACEBOOK:
            fb_status = "ok"
            for label, city in FACEBOOK_SITES:
                items, status = scrape_facebook(page, label, city)
                found.extend(items)
                if status == "expired":
                    fb_status = "expired"
                    break
        else:
            logging.info("Facebook checks are off (set ENABLE_FACEBOOK=1 to turn them on).")

        browser.close()

    new_items, new_ids = [], set()
    for item in found:
        lid = listing_id(item["url"])
        if lid in seen or lid in new_ids:
            continue
        new_ids.add(lid)
        new_items.append(item)

    logging.info(f"Matches this run: {len(found)}; new: {len(new_items)}")

    # Tell the user once when the Facebook login stops working; reset when it works again.
    if fb_status == "expired" and FB_EXPIRED_MARKER not in seen:
        if send_facebook_expired_email():
            seen.append(FB_EXPIRED_MARKER)
            save_seen(seen)
    elif fb_status == "ok" and FB_EXPIRED_MARKER in seen:
        seen.remove(FB_EXPIRED_MARKER)
        save_seen(seen)
        logging.info("Facebook login is working again.")

    if new_items:
        if send_email(f"Truck Alert: {len(new_items)} new 1500 4x4 pickup(s) under ${MAX_PRICE:,}",
                      format_alert(new_items)):
            seen.extend(new_ids)
            save_seen(seen)
    else:
        logging.info("No new trucks this run.")


if __name__ == "__main__":
    main()
