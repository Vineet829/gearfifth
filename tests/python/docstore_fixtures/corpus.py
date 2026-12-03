"""The retrieval evaluation set: made-up documents in every format, with questions.

Every document, name and number here is invented for the test. The questions
were written together with the documents and before any tuning of search; each
answerable question names its gold passages as (file, a piece of text the
passage must contain). Question kinds:

- "own": uses the document's own words;
- "para": asks in other words than the document uses;
- "multi": needs two passages or more;
- "none": has no answer in the corpus.
"""

from __future__ import annotations

from pathlib import Path

from . import make

KETTLE_MANUAL = [
    ("Title", "Corvel KX-2 Electric Kettle User Manual"),
    (None, "Thank you for choosing the Corvel KX-2. Read these instructions before first use."),
    ("Heading1", "Safety"),
    (
        None,
        "Use the kettle only with the base supplied. Never immerse the base or the cord in "
        "water. Keep the appliance out of reach of children under eight years.",
    ),
    ("Heading1", "Filling"),
    (
        None,
        "Fill between the MIN mark (0.5 litres) and the MAX mark (1.7 litres). Overfilling "
        "can cause boiling water to spurt from the spout.",
    ),
    ("Heading1", "Boiling"),
    (
        None,
        "Press the switch down; the blue light comes on. The kettle switches off by itself "
        "when the water boils. Boil-dry protection switches the heater off if the kettle is "
        "operated without water.",
    ),
    ("Heading1", "Descaling"),
    (
        None,
        "Mineral deposits build up faster in hard water areas. Descale every 3 months: fill "
        "with 1 litre of water and 2 tablespoons of citric acid, boil, leave overnight and "
        "rinse twice. Vinegar is not recommended because the smell lingers.",
    ),
    ("Heading1", "Cleaning"),
    (
        None,
        "The mesh filter lifts out from the spout. Wash it in warm soapy water. Wipe the "
        "outside with a damp cloth; do not use scouring pads.",
    ),
    ("Heading1", "Troubleshooting"),
    ("table", [["Sign", "Meaning", "What to do"],
               ["Light flashes red", "The heater is overheated", "Unplug and wait 10 minutes"],
               ["Kettle does not switch off", "Lid is open", "Close the lid until it clicks"]]),
    ("Heading1", "Warranty"),
    (
        None,
        "The warranty covers parts for 24 months and labour for 12 months from the date of "
        "purchase. Damage caused by limescale or by dropping the kettle is not covered. Keep "
        "the receipt.",
    ),
]  # fmt: skip

KETTLE_FAQ = """<!doctype html><html><head><title>Corvel KX-2 questions</title></head><body>
<nav>Home | Shop | Support</nav>
<main>
<h1>Frequently asked questions</h1>
<h2>Can I boil milk?</h2><p>No. Only boil water. Milk burns onto the element and blocks the
sensor.</p>
<h2>Why does my new kettle smell of plastic?</h2><p>A slight smell during the first uses is
normal. Boil a full kettle and pour the water away three times.</p>
<h2>Where is the serial number?</h2><p>On the label under the power base, starting with KX2-.</p>
<h2>How long is the cord?</h2><p>The power cord is 75 cm long and can be wound under the base.</p>
</main><footer>Contact</footer></body></html>"""

MINUTES = [
    (1, "Hillside Allotment Society: minutes of 10 March 2026"),
    (None, "Present: twelve plot holders. Chair: Mira Okafor. Notes: Jon Petit."),
    (2, "Treasurer's report"),
    (
        None,
        "The society's bank balance is 1,240 after paying the insurance. Two plot holders still "
        "owe last year's rent.",
    ),
    (2, "Decisions"),
    (
        None,
        "A new water tap will be fitted next to plot 14 before May. Four compost bins will be "
        "bought for the shared area. The annual fee rises to 45 per year from April.",
    ),
    (2, "Next meeting"),
    (None, "The next meeting is on 12 May at the clubhouse, 19:00."),
]

PLOTS = {
    "Plots": [
        ["Plot", "Holder", "Size m2", "Main crop"],
        [12, "Lena Fischer", 120, "Potatoes"],
        [13, "Ravi Menon", 90, "Onions"],
        [14, "Ada Lindqvist", 150, "Squash"],
        [15, "Tom Harlow", 100, "Strawberries"],
    ],
    "Fees": [["Year", "Fee"], [2025, 40], [2026, 45]],
    "Tools": [
        ["Tool", "Where", "Condition"],
        ["Rotavator", "Shed B", "needs a new belt"],
        ["Wheelbarrow", "Shed A", "good"],
    ],
}

PLANTING = """# Planting notes

These notes collect what has worked on the Hillside plots.

## Tomatoes

Sow seeds indoors in March on a sunny windowsill. Move the young plants outside after the
last frost, usually in mid-May, and pinch out side shoots every week.

## Garlic

Plant single cloves in October, pointed end up, 15 cm apart. Lift the bulbs in July when the
leaves turn yellow.

## Beans

Runner beans climb canes about 2 m tall. Water them well once the flowers appear.

## Pests

Slugs: set beer traps or put copper tape around pots. Aphids: spray with soapy water in the
evening.
"""

POLICY = """# Travel expense policy

This policy applies to every trip paid for by the company.

## Booking

Book economy class for flights shorter than 6 hours. Business class needs written approval
from a director.

## Hotels

The hotel cap is 140 per night, or 180 per night in capital cities. Breakfast may be included.

## Meals

The per diem for meals is 45 for each full day away.

## Mileage

Private cars are reimbursed at 0.30 per km.

## Receipts

Submit all receipts within 30 days of the end of the trip.

## Approval

A trip that costs more than 1,500 in total needs the manager's approval before booking.
"""

ITINERARY = dict(
    subject="Your trip to the Lisbon conference",
    body=(
        "Hello Sam,\n\nHere is your itinerary.\n\nFlight TP 1357 departs at 07:40 on 14 April "
        "and lands at 09:55 local time.\n\nHotel: Casa Azul, Rua das Flores 12. Booking "
        "reference QX7RT2. Check-in from 15:00.\n\nSafe travels,\nRobin"
    ),
)

CHOIR = [
    dict(
        subject="Rehearsal moved",
        body="Dear singers,\n\nFrom next week the rehearsal moves to Thursday at 19:30 in the "
        "church hall.\n\nNell",
    ),
    dict(
        subject="Piano tuner",
        body="The piano tuner visits on 3 June in the morning, so the hall is closed until noon.",
    ),
    dict(
        subject="Music for the concert",
        body="Please bring your sheet music for Spring Canon and the folk medley to every "
        "rehearsal.",
    ),
]

KICKOFF = [
    ("Project Heron kickoff", ["Goal: reduce support tickets by 20 % within a year"], None),
    ("Timeline", ["Pilot with two teams in September", "Full launch in January"], None),
    ("Team", ["Ana leads design", "Tomas leads the backend", "Priya runs testing"], None),
    (
        "Risks",
        ["Vendor API rate limits could slow the sync", "Mitigation: cache responses for an hour"],
        "The budget approved for the project is 85,000.",
    ),
]

STATUS = [
    ("Weekly status", ["Done: login page", "Next: payment flow"], None),
    ("Blocked", ["Waiting for the security review of the payment provider"], "Escalate Friday"),
]

RECIPES = [
    (
        "soup.xhtml",
        "<h1>Red lentil soup</h1><p>Fry one onion with two teaspoons of cumin. Add 250 g of "
        "red lentils and 1 litre of stock, then simmer for 25 minutes and blend.</p>",
    ),
    (
        "bread.xhtml",
        "<h1>Yogurt flatbread</h1><p>Mix 300 g of flour with 250 g of yogurt and a pinch of "
        "salt. Let the dough rest for 30 minutes, then cook each piece in a dry pan.</p>",
    ),
    (
        "cake.xhtml",
        "<h1>Lemon cake</h1><p>Beat butter and sugar, add three eggs, the zest of two lemons "
        "and flour. Bake at 180 °C for 40 minutes.</p>",
    ),
]

BACKUP = '''"""Rotate the nightly backups of the shared drive."""

import shutil
from pathlib import Path

DESTINATION = Path("/srv/backups")
KEEP_DAILY = 7  # daily copies kept
KEEP_WEEKLY = 4  # weekly copies kept, taken on Sundays


def rotate(copies: list[Path]) -> list[Path]:
    """Return the copies to delete: all but the newest daily and weekly ones."""
    copies = sorted(copies)
    daily = copies[-KEEP_DAILY:]
    weekly = [copy for copy in copies if copy.name.endswith("-sun")][-KEEP_WEEKLY:]
    return [copy for copy in copies if copy not in daily and copy not in weekly]


def remove(copies: list[Path]) -> None:
    for copy in copies:
        shutil.rmtree(copy)
'''

STREET = """Neighbourhood meeting, Elm Street

The street party will be held on 21 June from 14:00.

We need a road closure permit. Kim will contact the council before 1 May.

Volunteers are needed for tables and for the music.
"""

FRENCH = """# Recette de la crème brûlée

Mélanger les jaunes d'œufs avec le sucre, puis ajouter la crème chaude.

## Cuisson

Cuire au bain-marie à 150 °C pendant 45 minutes, puis laisser refroidir au réfrigérateur.

## Finition

Saupoudrer de sucre et caraméliser au chalumeau juste avant de servir.
"""

CHINESE = """办公室的无线网络密码每季度更换一次，新密码贴在前台。

访客网络的名称是 Guest-5G，不需要密码。

打印机在三楼的复印室。
"""

BUDGET = {
    "Budget": [
        ["Category", "Monthly"],
        ["Rent", 950],
        ["Electricity", 70],
        ["Internet", 35],
        ["Groceries", 320],
    ],
    "Savings": [["Goal", "Amount", "By"], ["Emergency fund", 5000, "December"]],
}

HANDBOOK = [
    ("Title", "Staff handbook"),
    ("Heading1", "Annual leave"),
    (
        None,
        "Full-time staff have 25 days of annual leave a year. At most 5 unused days can be "
        "carried over into the next year, and they must be taken by 31 March.",
    ),
    ("Heading1", "Sick leave"),
    (
        None,
        "Tell your manager before 10:00 on the first day of absence. From the fourth day a "
        "doctor's note is needed.",
    ),
    ("Heading1", "Parental leave"),
    (None, "Parents can take 16 weeks of paid parental leave in the first year."),
]

ROUTER = """<html><head><title>Home router help</title></head><body>
<h1>Router troubleshooting</h1>
<h2>Factory reset</h2><p>Hold the reset button on the back for 10 seconds until all lights blink.
All settings return to their defaults.</p>
<h2>Admin page</h2><p>Open 192.168.8.1 in a browser. The default user is admin.</p>
<h2>Lights</h2><p>Green: connected. Orange: no internet signal. Off: no power.</p>
</body></html>"""

STOCK_ROWS = [
    ("A-101", "steel screws 4x30", 1200, "shelf A1"),
    ("A-102", "steel screws 4x40", 800, "shelf A1"),
    ("A-201", "wall plugs", 2500, "shelf A2"),
    ("B-104", "brass hinges", 340, "shelf C3"),
    ("B-105", "door handles", 45, "shelf C4"),
    ("C-300", "wood glue", 60, "shelf D1"),
    ("C-310", "sandpaper sheets", 500, "shelf D2"),
    ("D-020", "paint brushes", 120, "shelf E1"),
]


def write(folder: Path) -> None:
    """Write the corpus into folder."""
    files: dict[str, bytes] = {
        "kettle/manual.docx": make.docx(KETTLE_MANUAL, title="Corvel KX-2 manual"),
        "kettle/faq.html": KETTLE_FAQ.encode(),
        "garden/minutes-2026-03.odt": make.odt(MINUTES, title="Allotment minutes"),
        "garden/plots.xlsx": make.xlsx(PLOTS),
        "garden/planting.md": PLANTING.encode(),
        "travel/policy.md": POLICY.encode(),
        "travel/itinerary.eml": make.eml(**ITINERARY),
        "club/choir.mbox": make.mbox([make.eml(**message) for message in CHOIR]),
        "projects/kickoff.pptx": make.pptx(KICKOFF),
        "projects/status.odp": make.odp(STATUS),
        "recipes/kitchen-notes.epub": make.epub("Kitchen Notes", RECIPES),
        "inventory/stock.csv": (
            "SKU,Item,Quantity,Location\n"
            + "".join(f"{sku},{item},{count},{shelf}\n" for sku, item, count, shelf in STOCK_ROWS)
        ).encode(),
        "code/backup.py": BACKUP.encode(),
        "notes/street-meeting.txt": STREET.encode(),
        "notes/creme-brulee.md": FRENCH.encode(),
        "notes/office-wifi.txt": CHINESE.encode(),
        "finance/budget.ods": make.ods(BUDGET),
        "hr/handbook.docx": make.docx(HANDBOOK),
        "support/router.html": ROUTER.encode(),
    }
    for name, data in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


# (kind, question, [(file, text the passage must contain), ...])
QUESTIONS: list[tuple[str, str, list[tuple[str, str]]]] = [
    # The documents' own words.
    ("own", "How often should the kettle be descaled?", [("kettle/manual.docx", "every 3 months")]),
    ("own", "What is the hotel cap per night in capital cities?", [("travel/policy.md", "180 per night")]),
    ("own", "When does flight TP 1357 depart?", [("travel/itinerary.eml", "07:40")]),
    ("own", "What is the booking reference of the hotel?", [("travel/itinerary.eml", "QX7RT2")]),
    ("own", "How long should the lentil soup simmer?", [("recipes/kitchen-notes.epub", "25 minutes")]),
    ("own", "Which shelf holds the brass hinges?", [("inventory/stock.csv", "brass hinges | 340 | shelf C3")]),
    ("own", "How many daily backup copies are kept?", [("code/backup.py", "KEEP_DAILY = 7")]),
    ("own", "When is the street party?", [("notes/street-meeting.txt", "21 June")]),
    ("own", "What is the mileage rate for private cars?", [("travel/policy.md", "0.30 per km")]),
    ("own", "At what temperature is the lemon cake baked?", [("recipes/kitchen-notes.epub", "180 °C")]),
    ("own", "How many days of annual leave do full-time staff have?", [("hr/handbook.docx", "25 days")]),
    ("own", "When does the piano tuner visit?", [("club/choir.mbox", "3 June")]),
    ("own", "What is the address of the router admin page?", [("support/router.html", "192.168.8.1")]),
    ("own", "What is the annual fee from April?", [("garden/minutes-2026-03.odt", "45 per year")]),
    ("own", "Who holds plot 14?", [("garden/plots.xlsx", "14 | Ada Lindqvist")]),
    ("own", "By how much should support tickets be reduced?", [("projects/kickoff.pptx", "20 %")]),
    ("own", "What is blocked waiting for the security review?", [("projects/status.odp", "security review")]),
    ("own", "How much is electricity in the monthly budget?", [("finance/budget.ods", "Electricity | 70")]),
    ("own", "crème brûlée cuisson température", [("notes/creme-brulee.md", "150 °C")]),
    ("own", "无线网络密码多久更换", [("notes/office-wifi.txt", "每季度")]),
    ("own", "Where is the serial number?", [("kettle/faq.html", "under the power base")]),
    ("own", "What does the rotavator need?", [("garden/plots.xlsx", "needs a new belt")]),
    # Other words than the documents use.
    ("para", "How do I remove limescale from my kettle?", [("kettle/manual.docx", "citric acid")]),
    ("para", "Can I heat milk in it?", [("kettle/faq.html", "Only boil water")]),
    ("para", "What happens if I switch it on empty?", [("kettle/manual.docx", "Boil-dry protection")]),
    ("para", "How much can I spend on food each day of a trip?", [("travel/policy.md", "per diem")]),
    ("para", "Until when can unused holiday days be moved to next year?", [("hr/handbook.docx", "31 March")]),
    ("para", "When should tomato seedlings go outdoors?", [("garden/planting.md", "mid-May")]),
    ("para", "How do I keep slugs away?", [("garden/planting.md", "beer traps")]),
    ("para", "How long should the bread dough rest?", [("recipes/kitchen-notes.epub", "30 minutes")]),
    ("para", "Which evening is choir practice now?", [("club/choir.mbox", "Thursday at 19:30")]),
    ("para", "When does the trial with the first teams begin?", [("projects/kickoff.pptx", "September")]),
    ("para", "How do I restore the router to factory settings?", [("support/router.html", "10 seconds")]),
    ("para", "Why is the light on my kettle blinking red?", [("kettle/manual.docx", "overheated")]),
    ("para", "How much money does the allotment society have?", [("garden/minutes-2026-03.odt", "1,240")]),
    ("para", "Who is responsible for the server side of Heron?", [("projects/kickoff.pptx", "Tomas")]),
    ("para", "By what time must I tell my boss that I am ill?", [("hr/handbook.docx", "before 10:00")]),
    ("para", "How much money was approved for Heron?", [("projects/kickoff.pptx", "85,000")]),
    ("para", "When do I put garlic in the ground?", [("garden/planting.md", "October")]),
    ("para", "What is the name of the guest wifi?", [("notes/office-wifi.txt", "Guest-5G")]),
    # Two passages or more.
    ("multi", "What are the hotel cap and the meal per diem?",
     [("travel/policy.md", "180 per night"), ("travel/policy.md", "per diem")]),
    ("multi", "Where will the new water tap go and who holds that plot?",
     [("garden/minutes-2026-03.odt", "plot 14"), ("garden/plots.xlsx", "Ada Lindqvist")]),
    ("multi", "How do I descale the kettle and does the warranty cover limescale damage?",
     [("kettle/manual.docx", "citric acid"), ("kettle/manual.docx", "limescale or by dropping")]),
    ("multi", "When are tomatoes sown and how are slugs controlled?",
     [("garden/planting.md", "Sow seeds indoors"), ("garden/planting.md", "beer traps")]),
    ("multi", "When is the Heron launch and what is the main risk?",
     [("projects/kickoff.pptx", "Full launch in January"), ("projects/kickoff.pptx", "rate limits")]),
    ("multi", "How much is the rent and what is the savings goal?",
     [("finance/budget.ods", "Rent | 950"), ("finance/budget.ods", "Emergency fund | 5000")]),
    ("multi", "When is choir rehearsal and which music should we bring?",
     [("club/choir.mbox", "Thursday at 19:30"), ("club/choir.mbox", "Spring Canon")]),
    ("multi", "Which spice goes in the lentil soup and how long does the lemon cake bake?",
     [("recipes/kitchen-notes.epub", "cumin"), ("recipes/kitchen-notes.epub", "40 minutes")]),
    # No answer in the documents.
    ("none", "What is the capital of Australia?", []),
    ("none", "How do I reset my intranet password?", []),
    ("none", "What water hardness setting does the dishwasher use?", []),
    ("none", "Who won the football match on Saturday?", []),
    ("none", "What does parking at the office cost?", []),
    ("none", "When does the swimming pool open?", []),
    ("none", "How many calories are in the lemon cake?", []),
    ("none", "What colour is the kettle?", []),
    ("none", "Do I need a visa for Lisbon?", []),
    ("none", "What is the price of the brass hinges?", []),
]  # fmt: skip
