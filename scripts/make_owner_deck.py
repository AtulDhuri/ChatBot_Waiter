"""Build the DineOS owner presentation: python scripts/make_owner_deck.py

Screenshots come from demo-recording/new-ui/ (scripts/capture_new_ui.py and
scripts/crop_ui_shots.py). Logo comes from static/Images/dineos-logo.png.
"""
from pathlib import Path
from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "demo-recording" / "new-ui"
LOGO = ROOT / "static" / "Images" / "dineos-logo.png"
OUT = ROOT / "DineOS-Owner-Presentation-v2.pptx"

# Professional palette: deep navy, slate greys, one muted gold accent
# (the gold matches the product's own button colour).
NAVY = RGBColor(0x0B, 0x1F, 0x3A)
NAVY_2 = RGBColor(0x14, 0x2B, 0x4D)
INK = RGBColor(0x1E, 0x29, 0x3B)
SLATE = RGBColor(0x64, 0x74, 0x8B)
LINE = RGBColor(0xE2, 0xE8, 0xF0)
PAPER = RGBColor(0xF8, 0xFA, 0xFC)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
GOLD = RGBColor(0xC8, 0xA2, 0x5A)
SOFT = RGBColor(0xCB, 0xD5, 0xE1)
FONT = "Segoe UI"

prs = Presentation()
prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
BLANK = prs.slide_layouts[6]
_page = [0]


def rect(slide, x, y, w, h, color, shape=MSO_SHAPE.RECTANGLE, line=None):
    r = slide.shapes.add_shape(shape, Inches(x), Inches(y), Inches(w), Inches(h))
    r.fill.solid(); r.fill.fore_color.rgb = color
    if line is None:
        r.line.fill.background()
    else:
        r.line.color.rgb = line; r.line.width = Pt(1)
    r.shadow.inherit = False
    if shape == MSO_SHAPE.ROUNDED_RECTANGLE:
        r.adjustments[0] = 0.08
    return r


def text(slide, x, y, w, h, s, size=18, bold=False, color=INK, align=PP_ALIGN.LEFT,
         anchor=MSO_ANCHOR.TOP, spacing=None):
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame; tf.word_wrap = True; tf.vertical_anchor = anchor
    tf.margin_left = tf.margin_right = 0
    for i, line in enumerate(s.split("\n")):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = align
        if spacing:
            p.line_spacing = spacing
        r = p.add_run(); r.text = line
        r.font.size = Pt(size); r.font.bold = bold; r.font.color.rgb = color; r.font.name = FONT
    return tb


def points(slide, x, y, w, items, size=17, gap=14):
    """Bullets drawn as a gold square marker + text, one per row."""
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(5))
    tf = tb.text_frame; tf.word_wrap = True
    tf.margin_left = tf.margin_right = 0
    for i, it in enumerate(items):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.space_after = Pt(gap); p.line_spacing = 1.1
        m = p.add_run(); m.text = "\u25A0   "
        m.font.size = Pt(size - 6); m.font.color.rgb = GOLD; m.font.name = FONT
        if isinstance(it, tuple):
            h = p.add_run(); h.text = it[0] + "  "
            h.font.size = Pt(size); h.font.bold = True; h.font.color.rgb = INK; h.font.name = FONT
            it = it[1]
        r = p.add_run(); r.text = it
        r.font.size = Pt(size); r.font.color.rgb = SLATE; r.font.name = FONT


def logo(slide, x, y, w):
    slide.shapes.add_picture(str(LOGO), Inches(x), Inches(y), width=Inches(w))


def content(title, kicker):
    """White slide, gold kicker + navy title, navy footer with logo and page number."""
    s = prs.slides.add_slide(BLANK)
    _page[0] += 1
    rect(s, 0, 0, 13.333, 7.5, WHITE)
    text(s, 0.75, 0.55, 9, 0.35, kicker.upper(), 12, True, GOLD)
    text(s, 0.75, 0.88, 11.8, 0.9, title, 30, True, NAVY)
    rect(s, 0.75, 1.72, 0.9, 0.05, GOLD)
    rect(s, 0, 6.95, 13.333, 0.55, NAVY)
    logo(s, 0.75, 7.06, 1.15)
    text(s, 11.0, 7.0, 1.6, 0.45, str(_page[0] + 1), 11, False, SOFT, PP_ALIGN.RIGHT, MSO_ANCHOR.MIDDLE)
    return s


def shot(slide, name, x, y, h=None, w=None, caption=None):
    """Screenshot with a thin frame; size by height or width keeping aspect."""
    path = UI / name
    iw, ih = Image.open(path).size
    if h is not None:
        w = h * iw / ih
    else:
        h = w * ih / iw
    frame = rect(slide, x - 0.06, y - 0.06, w + 0.12, h + 0.12, NAVY, MSO_SHAPE.ROUNDED_RECTANGLE)
    frame.adjustments[0] = 0.04
    slide.shapes.add_picture(str(path), Inches(x), Inches(y), Inches(w), Inches(h))
    if caption:
        text(slide, x - 0.3, y + h + 0.15, w + 0.6, 0.35, caption, 12, False, SLATE, PP_ALIGN.CENTER)
    return w, h


def card(slide, x, y, w, h, title, body, num=None):
    rect(slide, x, y, w, h, PAPER, MSO_SHAPE.ROUNDED_RECTANGLE, LINE)
    rect(slide, x, y + 0.25, 0.06, 0.55, GOLD)
    ty = y + 0.25
    if num:
        text(slide, x + 0.35, ty, w - 0.6, 0.4, num, 12, True, GOLD); ty += 0.38
    text(slide, x + 0.35, ty, w - 0.6, 0.5, title, 20, True, NAVY)
    text(slide, x + 0.35, ty + 0.6, w - 0.6, h - (ty - y) - 0.7, body, 14, False, SLATE, spacing=1.15)


def notes(slide, s):
    slide.notes_slide.notes_text_frame.text = s


# 1. Title -------------------------------------------------------------------
s = prs.slides.add_slide(BLANK)
rect(s, 0, 0, 13.333, 7.5, NAVY)
rect(s, 8.3, 0, 5.033, 7.5, NAVY_2)
logo(s, 0.85, 0.9, 3.4)
rect(s, 0.85, 2.55, 1.0, 0.06, GOLD)
text(s, 0.85, 2.85, 7.2, 1.8, "The AI waiter for\nyour restaurant", 44, True, WHITE, spacing=1.05)
text(s, 0.85, 4.6, 7.0, 1.2,
     "Guests ask, order and pay from their own phone.\nYour kitchen and manager see every order live.",
     18, False, SOFT, spacing=1.2)
text(s, 0.85, 6.6, 7, 0.4, "Presentation for restaurant owners", 12, False, GOLD)
pic = UI / "guest-05-cart-serving-order.png"
iw, ih = Image.open(pic).size
ph = 6.1; pw = ph * iw / ih
frame = rect(s, 10.8 - pw / 2 - 0.09, 0.7 - 0.09, pw + 0.18, ph + 0.18, RGBColor(0x02, 0x0A, 0x18), MSO_SHAPE.ROUNDED_RECTANGLE)
frame.adjustments[0] = 0.07
s.shapes.add_picture(str(pic), Inches(10.8 - pw / 2), Inches(0.7), Inches(pw), Inches(ph))
notes(s, "Open with the one-line promise. Offer to show it live on a phone before going through the slides.")

# 2. Problem -----------------------------------------------------------------
s = content("Where table service slows down today", "The problem")
probs = [
    ("Waiting", "Guests wait for a waiter to bring the menu, take the order and bring the bill."),
    ("Repeat questions", "Staff answer the same questions all day: ingredients, spice level, veg or non-veg."),
    ("Order mistakes", "Hand-written orders get misheard or lost between the table and the kitchen."),
    ("Course timing", "Guests cannot say which dish they want first, so courses arrive in the wrong order."),
    ("Busy billing", "Totalling bills and collecting payment ties up staff at peak hours."),
]
for i, (t, d) in enumerate(probs):
    col, row = i % 3, i // 3
    card(s, 0.75 + col * 4.0, 2.15 + row * 2.3, 3.75, 2.05, t, d)
notes(s, "Ask the owner which of these they see most. Focus the rest of the talk on that.")

# 3. Solution ----------------------------------------------------------------
s = content("One QR code runs the whole table", "The solution")
steps = [("01", "Ask", "Plain-language questions, answered from your own menu."),
         ("02", "Order", "Tap from the menu or type the order. It reaches the kitchen at once."),
         ("03", "Serve", "Guests set the order their dishes should arrive in."),
         ("04", "Pay", "Itemised bill and a UPI QR code with the amount filled in.")]
for i, (n, t, d) in enumerate(steps):
    card(s, 0.75 + i * 3.0, 2.2, 2.8, 2.9, t, d, n)
text(s, 0.75, 5.55, 11.8, 0.5, "Works in any phone browser. Guests download nothing and create no account.", 16, True, NAVY)

# 4. Ask ---------------------------------------------------------------------
s = content("Guests get answers without waiting for staff", "Guest experience  |  Ask")
points(s, 0.75, 2.2, 6.0, [
    ("Scan and start.", "The guest scans the table QR and picks eat-in or takeaway."),
    ("Ask anything.", "\"What vegetarian starters do you recommend?\" The answer uses your dishes and prices."),
    ("Your menu, not the internet.", "You upload the menu PDF once. No typing every dish by hand."),
])
shot(s, "guest-01-welcome.png", 7.5, 2.05, h=4.6)
shot(s, "guest-02-chat-answer.png", 10.15, 2.05, h=4.6)

# 5. Order -------------------------------------------------------------------
s = content("Order by tapping or by typing, like talking to a waiter", "Guest experience  |  Order")
points(s, 0.75, 2.2, 6.0, [
    ("Browse by category.", "Search, filter and add dishes with one tap."),
    ("Type the order.", "\"2 paneer tikka\" is matched to the menu and added to the cart with the price."),
    ("Always current.", "Sold-out dishes and price changes update live while the guest is browsing."),
])
shot(s, "guest-03-menu.png", 7.5, 2.05, h=4.6)
shot(s, "guest-04-nl-order.png", 10.15, 2.05, h=4.6)

# 6. Signature ---------------------------------------------------------------
s = content("Guests decide which dish arrives first", "Signature feature  |  Serving order")
points(s, 0.75, 2.2, 6.0, [
    ("Arrange before ordering.", "Guests drag dishes or use the arrow buttons: serve first, second, last."),
    ("Kitchen sees the sequence.", "The order is saved for every item and shown on the kitchen and manager screens."),
    ("Notes per dish.", "\"No onions\" travels with the item, not on a scrap of paper."),
    ("Result.", "Starters come before mains, dessert comes last, and fewer plates go back."),
])
shot(s, "guest-05-cart-serving-order.png", 7.5, 2.05, h=4.6)
shot(s, "guest-05b-cart-bottom.png", 10.15, 2.05, h=4.6)

# 7. Kitchen + tracking ------------------------------------------------------
s = content("The kitchen gets every order the moment it is placed", "Kitchen screen")
w, h = shot(s, "kitchen-board.png", 0.75, 2.15, w=6.0)
points(s, 0.75, 2.15 + h + 0.35, 6.6, [
    "Each ticket shows the table, items and time waiting. Late tickets are flagged.",
    "Staff move items through accepted, cooking and ready, one at a time or all at once.",
], 14, 6)
shot(s, "guest-08-live-tracking.png", 8.6, 2.05, h=4.6)
text(s, 10.85, 2.3, 2.1, 3.5, "The guest sees the same status on their phone.\n\nPlaced \u2192 Accepted \u2192 Preparing \u2192 Ready \u2192 Served",
     14, False, SLATE, spacing=1.2)

# 8. Manager -----------------------------------------------------------------
s = content("The manager sees the whole floor on one screen", "Manager dashboard")
points(s, 0.75, 2.2, 6.6, [
    ("Live numbers.", "Orders, revenue, delayed orders and average preparation time."),
    ("Every ticket.", "Status per dish, paid or unpaid, subtotal, tax and total."),
    ("One-tap actions.", "Print a receipt, mark a bill paid, or cancel an order."),
    ("Updates live.", "No refreshing and no walking to the kitchen to ask."),
])
shot(s, "manager-dashboard.png", 8.1, 2.05, h=4.6)

# 9. Payment -----------------------------------------------------------------
s = content("Bill and payment without chasing a waiter", "Billing and UPI")
points(s, 0.75, 2.2, 6.0, [
    ("Bill on the phone.", "Itemised, with tax calculated and included."),
    ("Scan to pay.", "The UPI QR already has the amount filled in. GPay, PhonePe, Paytm and BHIM can read it."),
    ("Pay now or at the end.", "Choose prepaid, or postpaid where orders add to one open table bill."),
    ("Table closes itself.", "After everything is served and paid, the table is free again."),
])
shot(s, "guest-06-order-placed.png", 7.5, 2.05, h=4.6)
shot(s, "guest-07-pay-qr.png", 10.15, 2.05, h=4.6)

# 10. Reports ----------------------------------------------------------------
s = content("Know what sells, every day", "Reports")
shot(s, "reports-overview.png", 0.75, 2.05, h=4.2)
points(s, 9.25, 2.2, 3.5, [
    "Revenue, orders and average order value",
    "Dine-in and takeaway split",
    "Revenue and order trends by date",
    "Top dishes and cancellations",
    "Export to CSV",
], 15, 10)

# 11. Benefits ---------------------------------------------------------------
s = content("What changes for your restaurant", "Benefits")
cols = [("For guests", "Answers in seconds\nChoice of serving order\nPay when they are ready"),
        ("For staff", "Fewer repeat questions\nNo hand-written tickets\nMore time for hospitality"),
        ("For you", "Live view of every table\nDaily sales reports\nThe same team serves more tables")]
for i, (t, b) in enumerate(cols):
    x = 0.75 + i * 4.0
    rect(s, x, 2.15, 3.75, 4.3, PAPER, MSO_SHAPE.ROUNDED_RECTANGLE, LINE)
    rect(s, x, 2.15, 3.75, 0.8, NAVY, MSO_SHAPE.ROUNDED_RECTANGLE).adjustments[0] = 0.2
    rect(s, x, 2.6, 3.75, 0.35, NAVY)
    text(s, x + 0.35, 2.15, 3.2, 0.8, t, 20, True, WHITE, anchor=MSO_ANCHOR.MIDDLE)
    points(s, x + 0.35, 3.3, 3.2, b.split("\n"), 16, 14)

# 12. Getting started --------------------------------------------------------
s = content("Live in your restaurant in four steps", "Getting started")
st = [("Upload your menu", "Send us the menu PDF. Dishes, prices and categories are read from it."),
      ("Set up tables and UPI", "Add tables, staff logins and your UPI ID."),
      ("Print table QR codes", "One QR per table, generated by DineOS."),
      ("Start serving", "Guests scan and order. The kitchen and manager screens go live.")]
rect(s, 1.25, 2.68, 10.8, 0.04, LINE)
for i, (t, d) in enumerate(st):
    x = 0.75 + i * 3.0
    c = rect(s, x + 0.1, 2.3, 0.8, 0.8, NAVY, MSO_SHAPE.OVAL)
    tf = c.text_frame; tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    p = tf.paragraphs[0]; p.alignment = PP_ALIGN.CENTER
    r = p.add_run(); r.text = str(i + 1)
    r.font.size = Pt(22); r.font.bold = True; r.font.color.rgb = GOLD; r.font.name = FONT
    text(s, x, 3.4, 2.75, 0.5, t, 18, True, NAVY)
    text(s, x, 3.95, 2.6, 1.5, d, 14, False, SLATE, spacing=1.15)
rect(s, 0.75, 5.6, 11.8, 0.9, PAPER, MSO_SHAPE.ROUNDED_RECTANGLE, LINE)
text(s, 1.1, 5.6, 11.2, 0.9, "Start with a free trial on real tables, then choose a monthly or yearly plan.",
     16, True, NAVY, anchor=MSO_ANCHOR.MIDDLE)

# 13. Close ------------------------------------------------------------------
s = prs.slides.add_slide(BLANK)
rect(s, 0, 0, 13.333, 7.5, NAVY)
logo(s, 0.85, 0.9, 2.8)
rect(s, 0.85, 2.75, 1.0, 0.06, GOLD)
text(s, 0.85, 3.05, 11, 1.0, "Let's try it at your restaurant", 40, True, WHITE)
text(s, 0.85, 4.1, 11, 0.8, "Next step: a pilot on a few tables, with your own menu.", 20, False, SOFT)
text(s, 0.85, 6.5, 11, 0.4, "DineOS", 12, True, GOLD)

prs.save(OUT)
print("saved", OUT)


