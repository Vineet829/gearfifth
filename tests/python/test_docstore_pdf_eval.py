"""The retrieval evaluation with PDF files: keyword search keeps its floors.

The evaluation corpus of docstore_fixtures/corpus.py is indexed together with
the PDF documents below (made up for this test, written by docstore_fixtures/
pdfs.py), and both question sets are scored by docstore_fixtures/evaluate.py.
The floors are the scores measured when the PDF questions were written, before
any tuning; the corpus alone keeps its own floors in test_docstore_eval.py.
Raise them when search improves; never lower them to let a change pass.
"""

import pytest
from docstore_fixtures import corpus, evaluate, pdfs

import gearfifth.docstore as docstore
from gearfifth.docstore import pdf

pytestmark = pytest.mark.skipif(
    not pdf.installed(), reason="PDF reading needs the pdf extra: uv sync --extra pdf"
)

DISHWASHER = [
    ["Brightwash DW-40 dishwasher", "User manual"],
    ["Contents: Installation, Programs, Water softener, Warranty."],
    [
        "Installation",
        "Connect the inlet hose to a cold water tap with a 3/4 inch thread. The drain hose "
        "must not be higher than 1 metre above the floor.",
    ],
    [
        "Programs",
        "Eco 50 °C takes 3 hours 15 minutes and uses 9 litres of water. Quick 35 °C takes "
        "30 minutes and suits lightly soiled dishes. Intensive 70 °C is for pans.",
    ],
    [
        "Water softener",
        "Set the hardness level from 1 to 7 to match your local water. Refill the salt "
        "container when the salt light comes on; it holds 1.2 kg of dishwasher salt.",
    ],
    [
        "Warranty",
        "Parts and labour are covered for 2 years from the date of purchase.",
        "Exclusions",
        "Damage caused by limescale, frost or a blocked filter is not covered.",
    ],
]

BULLETIN_LEFT = [
    "Recycling",
    "Glass is collected on the first Monday of each month. Garden waste bins are emptied "
    "every second Thursday from March to November.",
]
BULLETIN_RIGHT = [
    "Library",
    "The library opens at 9:30 on weekdays and closes at 13:00 on Saturdays. Overdue books "
    "cost 20 cents per day.",
]

SERVICE_ROWS = [
    ["Part", "Interval", "Last done"],
    ["Chain", "every 500 km", "12 May"],
    ["Brake pads", "every 2,000 km", "3 April"],
    ["Tyres", "every 4,000 km", "20 January"],
]


def _dishwasher() -> bytes:
    outline = [
        ("Installation", 2, 720, []),
        ("Programs", 3, 720, []),
        ("Water softener", 4, 720, []),
        ("Warranty", 5, 720, [("Exclusions", 5, 680, [])]),
    ]
    return pdfs.text_document(
        DISHWASHER,
        outline=outline,
        labels=b"0 << /S /r >> 2 << /S /D >>",
        title="Brightwash DW-40 user manual",
        compress=True,
    )


def _service_log() -> bytes:
    grid = b"".join(
        pdfs.show(72 + 140 * column, 700 - 16 * row, cell)
        for row, line in enumerate(SERVICE_ROWS)
        for column, cell in enumerate(line)
    )
    return pdfs.document([pdfs.lines(["Bicycle service log"]) + grid])


FILES = {
    "appliances/dishwasher-manual.pdf": _dishwasher,
    "council/bulletin.pdf": lambda: pdfs.document(
        [pdfs.two_columns(BULLETIN_LEFT, BULLETIN_RIGHT)]
    ),
    "bike/service-log.pdf": _service_log,
    "council/scan-2019.pdf": lambda: pdfs.document([pdfs.DRAW_IMAGE], image=True),
    "bike/receipt.pdf": lambda: pdfs.encrypted_document(["x"], user=b"tulip", owner=b"shop"),
}

MANUAL, BULLETIN, SERVICE = (
    "appliances/dishwasher-manual.pdf",
    "council/bulletin.pdf",
    "bike/service-log.pdf",
)

# (kind, question, [(file, text the passage must contain), ...]), written with the files.
QUESTIONS = [
    ("own", "How long does the Eco program take?", [(MANUAL, "3 hours 15 minutes")]),
    ("own", "How much salt does the salt container hold?", [(MANUAL, "1.2 kg")]),
    ("own", "When is glass collected?", [(BULLETIN, "first Monday of each month")]),
    ("own", "When does the library close on Saturdays?", [(BULLETIN, "13:00 on Saturdays")]),
    ("own", "What is the service interval for the chain?", [(SERVICE, "Chain every 500 km")]),
    ("own", "Which thread does the cold water tap need?", [(MANUAL, "3/4 inch thread")]),
    ("para", "How long is the dishwasher guaranteed?", [(MANUAL, "2 years from the date")]),
    ("para", "Is damage from limescale covered by the guarantee?", [(MANUAL, "not covered")]),
    ("para", "How high may the waste water pipe go?", [(MANUAL, "higher than 1 metre")]),
    ("para", "What is the fine for returning a library book late?", [(BULLETIN, "20 cents")]),
    ("para", "When were the brakes last serviced?", [(SERVICE, "3 April")]),
    ("multi", "How long does the quick program take and how much water does eco use?",
     [(MANUAL, "Quick 35 °C takes 30 minutes"), (MANUAL, "9 litres")]),
    ("multi", "When are garden waste bins emptied and when does the library open?",
     [(BULLETIN, "every second Thursday"), (BULLETIN, "opens at 9:30")]),
    ("none", "What is the warranty on the bicycle tyres?", []),
    ("none", "When is the swimming pool closed?", []),
]  # fmt: skip

# kind: (recall@5, recall@20, mrr@10)
PDF_FLOORS = {
    "own": (1.0, 1.0, 1.0),
    "para": (0.799, 1.0, 0.649),
    "multi": (1.0, 1.0, 1.0),
    "all": (0.922, 1.0, 0.864),
}
# The corpus questions in the same index. Four of them rank their answer one place
# lower than in the corpus alone, because the dishwasher manual shares their words
# (limescale, warranty, water tap): paraphrased MRR@10 0.642 instead of 0.649.
CORPUS_FLOORS = {
    "own": (1.0, 1.0, 1.0),
    "para": (0.777, 0.888, 0.641),
    "multi": (0.937, 1.0, 0.937),
    "all": (0.905, 0.957, 0.854),
}


@pytest.fixture(scope="module")
def index(tmp_path_factory):
    folder = tmp_path_factory.mktemp("corpus")
    home = tmp_path_factory.mktemp("home")
    corpus.write(folder)
    for name, write in FILES.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(write())
    built = docstore.build(folder, home=home)
    yield built
    built.close()


def test_the_pdfs_are_indexed_and_the_unreadable_ones_are_left_out_with_their_reason(index):
    assert index.documents == 19 + 3
    assert index.last_report.left_out == [
        ("bike/receipt.pdf", pdf.PASSWORD),
        ("council/scan-2019.pdf", pdf.SCANNED),
    ]
    locations = [passage.location for passage in index.read(MANUAL)]
    assert locations == [
        "page 1, labelled i",
        "page 2, labelled ii",
        "page 3, labelled 1 · Installation",
        "page 4, labelled 2 · Programs",
        "page 5, labelled 3 · Water softener",
        "page 6, labelled 4 · Warranty",
        "page 6, labelled 4 · Warranty › Exclusions",
    ]


def test_keyword_search_keeps_its_floor_on_pdf_questions(index):
    results = evaluate.run(index.search, QUESTIONS)
    scores = evaluate.summary(results)
    detail = evaluate.report(results)
    for kind, (recall5, recall20, mrr) in PDF_FLOORS.items():
        assert scores[kind]["recall@5"] >= recall5, detail
        assert scores[kind]["recall@20"] >= recall20, detail
        assert scores[kind]["mrr@10"] >= mrr, detail


def test_the_corpus_questions_keep_their_floor_with_the_pdfs_in_the_index(index):
    results = evaluate.run(index.search, corpus.QUESTIONS)
    scores = evaluate.summary(results)
    detail = evaluate.report(results)
    for kind, (recall5, recall20, mrr) in CORPUS_FLOORS.items():
        assert scores[kind]["recall@5"] >= recall5, detail
        assert scores[kind]["recall@20"] >= recall20, detail
        assert scores[kind]["mrr@10"] >= mrr, detail
