"""Check the Scaleform reader against a small fake of the game's memory.

The fake lays out text fields, their parents and render nodes exactly as they
sit in the real game, so the offsets, the walk up to the root and the colour
arithmetic are all exercised without the game running. A failure here is a
bug in the reader rather than a change in the game.
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sfv_access import buttons, scaleform as sf  # noqa: E402
from sfv_access.memory import Region  # noqa: E402

# The narrator learns the player's Fighter ID from the main menu's card and
# saves it, so from the first test on nothing may reach the real settings
# file: the pretend menus below, carrying "Dengster", wrote it over the
# user's own until 2026-09-28.
buttons.SETTINGS = Path(tempfile.gettempdir()) / "sfv-access-test-settings.json"
buttons.SETTINGS.unlink(missing_ok=True)
assert buttons.SETTINGS != ROOT / "settings.json"
buttons._settings = {}

ok = True


def check(label, condition, detail=""):
    global ok
    if condition:
        print(f"PASS  {label}{(': ' + detail) if detail else ''}")
    else:
        ok = False
        print(f"FAIL  {label}{(': ' + detail) if detail else ''}")


MODULE = 0x7FF600000000
HEAP = 0x10000000
GREY = (0.27, 0.27, 0.27, 1.0)
GOLD = (1.0, 0.89, 0.549, 1.0)
WHITE = (1.0, 1.0, 1.0, 1.0)


class FakeMemory:
    """One read-write heap page, with a bump allocator for laying out objects."""

    def __init__(self, size=0x11000):   # shaped like one of Scaleform's blocks
        self.buf = bytearray(size)
        self.top = 0x100

    def alloc(self, size):
        at = HEAP + self.top
        self.top += (size + 15) // 16 * 16
        return at

    def put(self, addr, fmt, *values):
        struct.pack_into(fmt, self.buf, addr - HEAP, *values)

    def read(self, address, size):
        off = address - HEAP
        if address <= 0 or off < 0 or off + size > len(self.buf):
            return None
        return bytes(self.buf[off : off + size])

    def ptr(self, a):
        b = self.read(a, 8)
        return struct.unpack("<Q", b)[0] if b else None

    u64 = ptr

    def u32(self, a):
        b = self.read(a, 4)
        return struct.unpack("<I", b)[0] if b else None

    def regions(self, max_size=1 << 31):
        return [Region(HEAP, len(self.buf), 0x04)]

    def regions_and_gaps(self, max_size, min_gap):
        return self.regions(max_size), []

    def query(self, address):
        return None


NODE_FLAG_WORD = sf.NODE_FLAGS


def display_object(mem, parent, x, y, tint, flags=None, children=0, bounds=True, name=None):
    """A display object with a render node placing it at (x, y) pixels in its parent.

    Without a parent it is a movie's root, flagged as one, unless `flags` says
    otherwise, as for a subtree cut loose from its movie. Its node has bounds,
    as real nodes do, unless `bounds` is False. `name` is its instance name,
    behind a name handle and a string node as in the game.
    """
    if flags is None:
        flags = sf.MOVIE_ROOT_FLAGS | 1 if parent == 0 else 1
    obj = mem.alloc(0x360)
    entry = mem.alloc(0x20)
    data = mem.alloc(0xA0)
    mem.put(obj + sf.DISPLAY_PARENT, "<Q", parent)
    mem.put(obj + sf.DISPLAY_RENDER_NODE, "<Q", entry)
    mem.put(obj + sf.DISPLAY_CHILD_COUNT, "<I", children)
    mem.put(entry + sf.RENDER_NODE_DATA, "<Q", data)
    mem.put(data + NODE_FLAG_WORD, "<H", flags)
    mem.put(data + sf.NODE_MATRIX, "<8f", 1, 0, 0, x * 20, 0, 1, 0, y * 20)
    mem.put(data + sf.NODE_CXFORM, "<8f", *tint, 0, 0, 0, 0)
    if bounds:
        mem.put(data + sf.NODE_BOUNDS, "<8f", -40, -20, 4000, 900, -40, -20, 4000, 900)
    if name is not None:
        handle, node = mem.alloc(0x30), mem.alloc(0x20)
        chars = mem.alloc(len(name) + 1)
        mem.buf[chars - HEAP : chars - HEAP + len(name)] = name.encode("ascii")
        mem.put(obj + sf.DISPLAY_NAME, "<Q", handle)
        mem.put(handle + sf.NAME_HANDLE_NAME, "<Q", node)
        mem.put(node, "<Q", chars)
    return obj


def text_field(mem, parent, x, y, paragraphs, tint=WHITE, flags=1, separate=False, box=(2000, 400)):
    """A text field with its DocView and text.

    The listener lives inside the field on the main menu, and in its own
    allocation elsewhere, the case the first reader missed. `separate` puts it
    after a gap of unrelated memory.
    """
    field = display_object(mem, parent, x, y, tint, flags)
    if separate:
        mem.alloc(0x400)
        listener = mem.alloc(0x200) + 0x130
    else:
        listener = field + 0x2F0
    mem.put(listener + sf.LISTENER_OWNER, "<Q", field)
    docview = mem.alloc(0x100)
    styled = mem.alloc(0x40)
    array = mem.alloc(8 * max(len(paragraphs), 1))
    mem.put(docview, "<Q", MODULE + sf.DOCVIEW_VTABLE)
    mem.put(docview + sf.DOCVIEW_TEXT, "<Q", styled)
    mem.put(docview + sf.DOCVIEW_LISTENER, "<Q", listener)
    mem.put(docview + sf.DOCVIEW_SIZE, "<2f", *box)
    mem.put(styled, "<Q", MODULE + sf.STYLED_TEXT_VTABLE)
    mem.put(styled + sf.TEXT_PARAGRAPHS, "<Q", array)
    mem.put(styled + sf.TEXT_PARAGRAPH_COUNT, "<Q", len(paragraphs))
    for i, text in enumerate(paragraphs):
        encoded = (text + "\0").encode("utf-16-le")
        chars = mem.alloc(len(encoded))
        mem.buf[chars - HEAP : chars - HEAP + len(encoded)] = encoded
        para = mem.alloc(0x50)
        mem.put(para, "<QQQ", chars, len(text) + 1, len(text) + 1)
        mem.put(array + i * 8, "<Q", para)
    return docview


mem = FakeMemory()
root = display_object(mem, 0, 0, 0, WHITE)
menu = display_object(mem, root, 400, 200, WHITE)
arcade_item = display_object(mem, menu, 0, 0, GREY)
training_item = display_object(mem, menu, 0, 480, GOLD)
text_field(mem, arcade_item, 42, 19, ["ARCADE"])
text_field(mem, training_item, 42, 19, ["TRAINING"])
text_field(mem, root, 110, 992, ["Enjoy battle without worrying about a time limit.\r"], separate=True)
text_field(mem, root, 100, 100, ["Two lines\r", "of text"])
# The Exit prompt's question has its own node's visible bit clear while on
# screen; a date line that never shows is hidden by its parent's.
text_field(mem, menu, 0, 700, ["Flag word clear"], flags=0)
text_field(mem, display_object(mem, root, 0, 0, WHITE, flags=0), 0, 0, ["Parent switched off"])
text_field(mem, root, -1920, 0, ["Off to the side"])
text_field(mem, root, 300, 300, ["Faded out"], tint=(1, 1, 1, 0))
text_field(mem, root, 500, 500, ["   "])
orphan = text_field(mem, 0, 10, 10, ["Detached"])

# A DocView left behind by a closed screen: its field no longer has a node.
stale = text_field(mem, root, 5, 5, ["Close"])
listener = mem.ptr(stale + sf.DOCVIEW_LISTENER)
mem.put(mem.ptr(listener + sf.LISTENER_OWNER) + sf.DISPLAY_RENDER_NODE, "<Q", 0)

reader = sf.ScaleformText(mem, MODULE)

found = reader.docviews()
check("sweep finds every DocView", len(found) == 11, f"{len(found)} found")

shown = reader.items()
texts = [it.text for it in shown]
check(
    "shown fields in reading order",
    texts == ["Two lines\nof text", "ARCADE", "TRAINING", "Flag word clear",
              "Enjoy battle without worrying about a time limit."],
    repr(texts),
)

by_text = {it.text: it for it in shown}
training = by_text.get("TRAINING")
arcade = by_text.get("ARCADE")
check("position composes up the parents", training is not None and (training.x, training.y) == (442, 699),
      f"{(training.x, training.y) if training else None}")
check("tint multiplies up the parents", training is not None and training.highlighted,
      f"{training.tint if training else None}")
check("an unselected entry is not highlighted", arcade is not None and not arcade.highlighted,
      f"{arcade.tint if arcade else None}")
check("paragraph terminators stripped", "Two lines\nof text" in by_text)

everything = {it.text: it for it in reader.items(everything=True)}
check("a field's own clear visible bit does not hide it", "Flag word clear" in by_text)
check("a parent's clear visible bit does", "Parent switched off" in everything
      and not everything["Parent switched off"].shown)
check("off the stage is not shown", "Off to the side" in everything and not everything["Off to the side"].shown)
check("fully transparent is not shown", "Faded out" in everything and not everything["Faded out"].shown)
check("blank text is not shown", "   " in everything and not everything["   "].shown)
check("detached field is not shown", "Detached" in everything and not everything["Detached"].shown)
check("stale DocView is kept only when asked", "Close" in everything and everything["Close"].depth == 0)

# A DocView whose text object has the wrong vtable is not a text field at all.
mem.put(mem.ptr(stale + sf.DOCVIEW_TEXT), "<Q", MODULE + 0x1234)
check("wrong StyledText vtable is refused", reader.field_text(stale) is None)

# What a move lands on. These are the main menu as the watch mode logged it.
def item(text, x, y, tint=WHITE):
    return sf.TextItem(text, x, y, tint, 7)


def main_menu(banner, description, lit=None):
    entries = [("ARCADE", 442, 219), ("STORY", 442, 339), ("VERSUS", 442, 459)]
    out = [item("Dengster", 1379, 53), item(banner, 799, 452), item(description, 110, 992)]
    out += [item(t, x, y, GOLD if t == lit else GREY) for t, x, y in entries]
    return out


on_arcade = main_menu("Fighting Chance", "A single player mode.", lit="ARCADE")
on_story = main_menu("Fighting Chance", "Play through the storylines.", lit="STORY")
on_exit = main_menu("EXIT", "The application will close.")
on_login = main_menu("LOGIN", "Log into server.")
advert_rotated = main_menu("Nostalgia Collection", "The application will close.")
on_info = main_menu("Nostalgia Collection", "Go to the purchase screen.")

check("gold text is what a move lands on", sf.landed_on(on_arcade, on_story) == ["STORY"],
      repr(sf.landed_on(on_arcade, on_story)))
check("an icon is named by the banner", sf.landed_on(on_arcade, on_exit) == ["EXIT"],
      repr(sf.landed_on(on_arcade, on_exit)))
check("icon to icon", sf.landed_on(on_exit, on_login) == ["LOGIN"], repr(sf.landed_on(on_exit, on_login)))
check("nothing else changed, so the description", sf.landed_on(advert_rotated, on_info) == ["Go to the purchase screen."],
      repr(sf.landed_on(advert_rotated, on_info)))
check("a whole new screen falls back to the description",
      sf.landed_on([], on_exit) == ["The application will close."], repr(sf.landed_on([], on_exit)))
check("a rotating advert is not a move", sf.selection_key(on_exit) == sf.selection_key(advert_rotated))
check("moving along the icon row is a move", sf.selection_key(on_exit) != sf.selection_key(on_login))
check("the footer is found by where it sits", (sf.footer(on_exit) or item("", 0, 0)).text == "The application will close.")
label_gone = [it for it in on_exit if it.text != "EXIT"]
check("labels vanishing mid-move say nothing", sf.landed_on(on_exit, label_gone) == [],
      repr(sf.landed_on(on_exit, label_gone)))


# The Exit prompt, laid out as recorded: a panel holding the question and a row
# of two buttons. The selected button has four more children, its outline and
# fill, and its label sits one level further down inside them.
def exit_prompt(selected, question="Are you sure you want to close the application?",
                behind=("The application will close.", WHITE)):
    """The prompt over a screen. `selected` of None is the moment before either
    button has taken the selection, with the question already showing."""
    mem = FakeMemory()
    root = display_object(mem, 0, 0, 0, WHITE)
    text_field(mem, display_object(mem, root, 110, 992, behind[1]), 0, 0, [behind[0]])
    panel = display_object(mem, root, 0, 340, WHITE)
    text_field(mem, panel, 520, 100, [question], tint=(0.62, 0.62, 0.62, 0.5), flags=0, separate=True)
    text_field(mem, panel, 960, 274, ["wwwwwwwwwwwwwwwwwww"], flags=0)
    row = display_object(mem, panel, 960, 350, WHITE)
    for label, x in (("Yes ", -233), ("No", 233)):
        if label.strip() == selected:
            button = display_object(mem, row, x, 0, WHITE, children=6)
            layer = display_object(mem, button, 201, -19, WHITE)
            text_field(mem, layer, 0, 0, [label], tint=(1, 1, 1, 0.15), separate=True)
        else:
            button = display_object(mem, row, x, 0, WHITE, children=2)
            text_field(mem, button, 0, 0, [label], separate=True)
    return sf.ScaleformText(mem, MODULE).items()


menu_only = [it for it in exit_prompt("No") if it.text == "The application will close."]
question_first = exit_prompt(None)
on_no = exit_prompt("No")
on_yes = exit_prompt("Yes")
chosen = [it.text.strip() for it in on_no if it.chosen]
check("the button with the outline is the selected one", chosen == ["No"], repr(chosen))
check("and it follows the selection", [it.text.strip() for it in on_yes if it.chosen] == ["Yes"])
check("the question is shown though its flag word is clear",
      any("Are you sure" in it.text for it in on_no))
check("opening the prompt reads the question, then the answer",
      sf.landed_on(menu_only, on_no) == ["Are you sure you want to close the application?", "No"],
      repr(sf.landed_on(menu_only, on_no)))
check("moving to the other answer reads only that answer", sf.landed_on(on_no, on_yes) == ["Yes "],
      repr(sf.landed_on(on_no, on_yes)))
check("a dialog move is a move", sf.selection_key(on_no) != sf.selection_key(on_yes))
check("the prompt's placeholder is never shown", not any("wwww" in it.text for it in on_no))
check("the question is read even if it showed before the buttons",
      sf.landed_on(question_first, on_no) == ["Are you sure you want to close the application?", "No"],
      repr(sf.landed_on(question_first, on_no)))
closed = [it for it in on_no if it.text == "The application will close."] + [item("  Fighter Profile", 1310, 948)]
check("closing the prompt says nothing", sf.landed_on(on_no, closed) == [], repr(sf.landed_on(on_no, closed)))

# The Trials notice in Challenges: the prompt's template with one button, Close.
NOTICE = "Some combos or move properties in Trials and Demonstrations may be different from the current patched version of the game."


def notice(message=NOTICE, children=6):
    mem = FakeMemory()
    root = display_object(mem, 0, 0, 0, WHITE)
    text_field(mem, display_object(mem, root, 157, 199, GOLD), 0, 0, ["Trials"])
    panel = display_object(mem, root, 0, 340, WHITE)
    if message:
        text_field(mem, display_object(mem, panel, 520, 100, WHITE), 0, 0, [message],
                   tint=(0.62, 0.62, 0.62, 0.5), flags=0, separate=True)
    text_field(mem, panel, 960, 274, ["wwwwwwwwwwwwwwwwwww"], flags=0)
    row = display_object(mem, panel, 1161, 331, WHITE, children=1)
    button = display_object(mem, row, 0, 0, WHITE, children=children)
    layer = display_object(mem, button, 0, 0, WHITE)
    text_field(mem, layer, 0, 0, ["Close"], tint=(1, 1, 1, 0.15), separate=True)
    return sf.ScaleformText(mem, MODULE).items()


behind = [it for it in notice() if it.text == "Trials"]
check("a notice's only button, built as a chosen one, is selected and reads the message first",
      sf.landed_on(behind, notice()) == [NOTICE, "Close"], repr(sf.landed_on(behind, notice())))
check("the read key's prompt message is the question, without the answers",
      sf.prompt_message(on_yes) == ["Are you sure you want to close the application?"],
      repr(sf.prompt_message(on_yes)))
check("a notice's message for the read key, before its one button",
      sf.prompt_message(notice()) == [NOTICE], repr(sf.prompt_message(notice())))
check("no prompt message on a menu", sf.prompt_message(on_story) == [] and sf.prompt_message(question_first) == [])
check("a lone label without a message beside it is not a notice",
      not any(it.chosen for it in notice(message=None)))
def short_list(cursor, extra_difference=False):
    """A command list section of two moves as read live: rows of sixteen parts,
    the third shown only on the row the cursor is on."""
    tree = {}

    def node(obj, kids=(), flags=1):
        tree[obj] = {"kids": list(kids), "cx": (1, 1, 1, 1), "flags": flags}

    rows = []
    for r in range(2):
        base = 100 * (r + 1)
        parts = [base + p for p in range(16)]
        for p, part in enumerate(parts):
            visible = (r == cursor) if p == 2 else not (extra_difference and p == 7 and r == 1)
            node(part, flags=1 if visible else 0)
        node(base, parts)
        rows.append(base)
    node(50, [60] + rows)
    node(60, [61])
    node(61)
    kids = lambda o: tree.get(o, {}).get("kids", [])
    look = lambda o: (tree[o]["cx"], tree[o]["flags"]) if o in tree else None
    return sf.highlighted_row(kids, look, sf.grid_tiles(kids, 50, minimum=sf.SHORT_LIST_ROWS))


check("a list of two rows is read by its one part shown on the cursor's row",
      short_list(cursor=1) == 200 and short_list(cursor=0) == 100)
check("but not when a second part differs too", short_list(cursor=1, extra_difference=True) is None)
check("nor is one under a button without the chosen button's layers",
      not any(it.chosen for it in notice(children=2)))

# From the Training pause menu the prompt opens over a gold entry that stays gold.
training_question = "Exit current mode and return to Main Menu. Are you sure?"
t_open = exit_prompt(None, training_question, ("Go to Main Menu", GOLD))
t_yes = exit_prompt("Yes", training_question, ("Go to Main Menu", GOLD))
t_no = exit_prompt("No", training_question, ("Go to Main Menu", GOLD))
check("a prompt over a gold menu still finds its selection",
      [it.text.strip() for it in t_yes if it.chosen] == ["Yes"])
check("and reads its question, not the gold entry behind it",
      sf.landed_on(t_open, t_yes) == [training_question, "Yes "], repr(sf.landed_on(t_open, t_yes)))
check("moving in it reads the answer", sf.landed_on(t_yes, t_no) == ["No"], repr(sf.landed_on(t_yes, t_no)))
gap = [it for it in t_yes if not it.chosen and it.text.strip() not in ("Yes", "No")]
groups = frozenset(it.group for it in t_yes if it.chosen)
check("a read between the answers does not reopen the prompt",
      sf.landed_on(gap, t_no, groups) == ["No"], repr(sf.landed_on(gap, t_no, groups)))
check("nor does anything get said for that read", sf.landed_on(t_yes, gap, groups) == [],
      repr(sf.landed_on(t_yes, gap, groups)))

# The Favorite Character grid: every name dimmed to 0.75 but the one you are on.
DIM = (0.75, 0.75, 0.75, 1.0)
ROSTER = ["RYU", "KEN", "CHUN-LI", "CAMMY", "NASH", "M. BISON", "VEGA", "BIRDIE"]


def character_grid(on, heading=None, gold=None):
    mem = FakeMemory()
    root = display_object(mem, 0, 0, 0, WHITE)
    grid = display_object(mem, root, 1000, 300, WHITE)
    if heading:
        text_field(mem, display_object(mem, grid, 0, -60, WHITE), 0, 0, [heading], box=(9000, 800))
    for i, name in enumerate(ROSTER):
        tint = GOLD if name == gold else (WHITE if name == on else DIM)
        tile = display_object(mem, grid, 164 * (i % 4), 52 * (i // 4), WHITE)
        text_field(mem, tile, 37, 26, [name], tint=tint)
    text_field(mem, root, 1041, 857, [on or "RYU"], box=(6000, 900))
    return sf.ScaleformText(mem, MODULE).items()


on_ryu, on_ken = character_grid("RYU"), character_grid("KEN")
check("the brighter tile in a grid is the selected one",
      [it.text for it in on_ken if it.chosen] == ["KEN"], repr([it.text for it in on_ken if it.chosen]))
check("moving in the grid says the name once, not the label that repeats it",
      sf.landed_on(on_ryu, on_ken) == ["KEN"], repr(sf.landed_on(on_ryu, on_ken)))
check("a heading brighter than dim entries is not a selection",
      not any(it.chosen for it in character_grid(None, heading="Favorite Character")))
check("gold in the group leaves it to the gold",
      [it.text for it in character_grid("RYU", gold="VEGA") if it.selected] == ["VEGA"])

# The Favorite Stage grid, as recorded: tiles of seven parts, the selected one
# with its outline switched on and its picture undimmed, and a label five
# levels away naming the stage, where the category tab is seven.
def stage_screen(selected=1, names=("???", "The Grid", "Dojo", "Ring of Pride", "Ring of Destiny", "Ring of Power"),
                 first_tile=1000):
    tree = {}
    def node(obj, kids=(), cx=(1, 1, 1, 1), flags=1):
        tree[obj] = {"kids": list(kids), "cx": cx, "flags": flags}
    tiles = []
    for i in range(len(names)):
        tile = first_tile + i * 10
        parts = [tile + p for p in range(1, 8)]
        on = i == selected
        node(parts[0], flags=1 if on else 0)                                      # outline
        node(parts[2], cx=(1, 1, 1, 1) if on else (0.4, 0.4, 0.4, 1))             # picture
        for p in (parts[1], *parts[3:]):
            node(p)
        node(tile, parts)
        tiles.append(tile)
    node(998)
    node(999, [998])                   # the scroll bar, one part, not a tile
    node(900, [999] + tiles)           # the grid
    node(800, [900]); node(700, [800, 610]); node(610, [611]); node(611, [612]); node(612, [613])
    node(600, [700, 500]); node(500, [501]); node(501, [502]); node(502, [503])
    node(1, [600])                     # the movie root
    parent = {k: p for p, v in tree.items() for k in v["kids"]}
    def chain(leaf):
        out = [leaf]
        while out[-1] in parent:
            out.append(parent[out[-1]])
        return tuple(out)
    label = sf.TextItem(names[selected or 0], 1058, 811, WHITE, 0, chain=chain(613))
    tab = sf.TextItem("ALL", 1196, 237, WHITE, 0, chain=chain(503))
    for it in (label, tab):
        it.depth = len(it.chain)
    up = [900]
    while up[-1] in parent:
        up.append(parent[up[-1]])
    return tree, [label, tab], up


tree, texts, up = stage_screen(selected=3)
kids = lambda o: tree.get(o, {}).get("kids", [])
look = lambda o: (tree[o]["cx"], tree[o]["flags"]) if o in tree else None
grids = sf.find_grids(kids, {1})
check("a grid of picture tiles is found, and the one-part scroll bar is not a tile",
      list(grids) == [900] and len(grids[900]) == 6, repr({k: len(v) for k, v in grids.items()}))
check("the tile with its outline on and picture undimmed is the selected one",
      sf.selected_tile(kids, look, grids[900]) == 1030)
check("the stage is named by the nearest label, not the category tab",
      getattr(sf.name_for_grid(up, texts), "text", None) == "Ring of Pride")
tree2, _, _ = stage_screen(selected=None)
check("a grid with nothing standing out selects nothing",
      sf.selected_tile(lambda o: tree2.get(o, {}).get("kids", []),
                       lambda o: (tree2[o]["cx"], tree2[o]["flags"]) if o in tree2 else None, grids[900]) is None)
scrolled, _, _ = stage_screen(selected=4, first_tile=5000)
skids = lambda o: scrolled.get(o, {}).get("kids", [])
slook = lambda o: (scrolled[o]["cx"], scrolled[o]["flags"]) if o in scrolled else None
check("a grid that scrolled to new tiles is read from its tiles as they are now",
      sf.selected_tile(skids, slook, sf.grid_tiles(skids, 900)) == 5040)

# Random Stage Settings, as logged on 2026-09-23: tiles of six parts, the
# cursor's outline shown on its tile alone, a stage left out dimmed to 0.4,
# and a stage not owned carrying a shopping cart in its fifth part.
def random_stages(cursor, dimmed=(), carts=()):
    tree = {}
    def node(obj, kids=(), cx=(1, 1, 1, 1), flags=1):
        tree[obj] = {"kids": list(kids), "cx": cx, "flags": flags}
    tiles = []
    for i in range(6):
        tile = 2000 + i * 20
        parts = [tile + p for p in range(1, 7)]
        node(parts[0], flags=1 if i == cursor else 0)                         # outline
        node(parts[2], cx=(0.4, 0.4, 0.4, 1) if i in dimmed else (1, 1, 1, 1))  # picture
        badge = [tile + 10, tile + 11] if i in carts else [tile + 10]
        node(tile + 10, flags=0)                                              # the empty shape every tile has
        if i in carts:
            node(tile + 11, [tile + 12]); node(tile + 12)                     # the cart
        node(parts[4], badge)
        for p in (parts[1], parts[3], parts[5]):
            node(p)
        node(tile, parts)
        tiles.append(tile)
    return (lambda o: tree.get(o, {}).get("kids", []),
            lambda o: (tree[o]["cx"], tree[o]["flags"]) if o in tree else None, tiles)


rkids, rlook, rtiles = random_stages(cursor=2, dimmed={1, 2, 4}, carts={4})
check("with stages dimmed, the brighter-tile rule cannot tell the cursor",
      sf.selected_tile(rkids, rlook, rtiles) is None)
check("the outline shown on one tile alone marks it",
      sf.highlighted_row(rkids, rlook, rtiles) == rtiles[2])
check("a stage is in the random pool, left out, or not owned",
      [sf.random_stage_state(rkids, rlook, t) for t in (rtiles[0], rtiles[1], rtiles[4])]
      == [(True, True), (True, False), (False, False)])
check("the tab above a stage grid is found two levels past the stage's name",
      getattr(sf.name_for_grid(up, [texts[1]], sf.GRID_TAB_REACH), "text", None) == "ALL"
      and sf.name_for_grid(up, [texts[1]]) is None)
on = [sf.TextItem("ALL", 1196, 237, WHITE, 5, chosen=True),
      sf.TextItem("Ring of Destiny", 1058, 811, WHITE, 5, chosen=True, slot=2040, ticked=True)]
off = [on[0], sf.TextItem("Ring of Destiny", 1058, 811, WHITE, 5, chosen=True, slot=2040, ticked=False)]
cart = [on[0], sf.TextItem("Metro City Bay Area", 1058, 811, WHITE, 5, chosen=True, slot=2080, note="Not owned")]
main = [sf.TextItem("SFV Main Stages", 1196, 237, WHITE, 5, chosen=True),
        sf.TextItem("The Grid Alternative", 1058, 811, WHITE, 5, chosen=True, slot=2000, ticked=True)]
check("arriving says the tab, the stage and whether it is in",
      sf.landed_on([], on) == ["ALL", "Ring of Destiny", "Ticked"], repr(sf.landed_on([], on)))
check("switching it off says so alone",
      sf.landed_on(on, off) == ["Not ticked"], repr(sf.landed_on(on, off)))
check("moving to a stage not owned says so",
      sf.landed_on(on, cart) == ["Metro City Bay Area", "Not owned"], repr(sf.landed_on(on, cart)))
check("switching tabs says the tab, then the stage",
      sf.landed_on(on, main) == ["SFV Main Stages", "The Grid Alternative", "Ticked"], repr(sf.landed_on(on, main)))

locked_a = [sf.TextItem("???", 1058, 811, WHITE, 5, chosen=True, slot=1000)]
locked_b = [sf.TextItem("???", 1058, 811, WHITE, 5, chosen=True, slot=1010)]
check("moving between two locked stages of the same name is still a move",
      sf.selection_key(locked_a) != sf.selection_key(locked_b) and sf.landed_on(locked_a, locked_b) == ["???"])

# The menu music list, as recorded: each row a background, a highlight bar,
# the holder of the song's name, and left of it a tick box whose holder has two
# bare shapes and, when ticked, the tick.
def music_list(ticks, box_x=184, look_alike=False, alike_needed=2):
    tree, next_id = {}, [10]
    def node(kids=(), x=0):
        next_id[0] += 1
        tree[next_id[0]] = {"kids": list(kids), "x": x}
        return next_id[0]
    rows, labels = [], []
    for ticked in ticks:
        name = node([node()], x=244)
        if look_alike:   # the Sound Settings tabs: same outline, different contents
            holder = node([node([node()]), node()])
        else:
            holder = node([node(), node()] + ([node([node()])] if ticked else []))
        box = node([node(), holder], x=box_x)
        row = node([node([node(), node([node()])]), node([node(), node()]), name, box])
        rows.append(row)
        labels.append((node(), name, row))
    rows_holder = node(rows)
    kids = lambda o: tree.get(o, {}).get("kids", [])
    x_of = lambda o: tree[o]["x"] if o in tree else None
    return [sf.tick_state(kids, x_of, (label, name, row, rows_holder), alike_needed) for label, name, row in labels]


check("a ticked and an unticked song read as such", music_list([True, False, True, True]) == [True, False, True, True])
check("rows built alike on another screen are not a checklist",
      music_list([True, False, True], look_alike=True) == [None, None, None])
check("a list of two is not taken for a checklist", music_list([True, False]) == [None, None])
check("except where a screen asks for one other row, as Random Stage Settings' Setting menu does",
      music_list([True, False], alike_needed=1) == [True, False])
check("a box right of the name is not a tick box", music_list([True, True, True], box_x=400) == [None, None, None])

on_song = [sf.TextItem("Main Menu", 747, 439, GOLD, 9, ticked=True)]
on_unticked = [sf.TextItem("Main Menu", 747, 439, GOLD, 9, ticked=False)]
on_next = [sf.TextItem("Bustling Side Street", 747, 482, GOLD, 9, ticked=False)]
check("moving to a song says its name and whether it is ticked",
      sf.landed_on(on_song, on_next) == ["Bustling Side Street", "Not ticked"], repr(sf.landed_on(on_song, on_next)))
check("ticking the song you are on says only the new state",
      sf.selection_key(on_song) != sf.selection_key(on_unticked)
      and sf.landed_on(on_song, on_unticked) == ["Not ticked"], repr(sf.landed_on(on_song, on_unticked)))

# The Custom tab of the menu music list: rows of the same parts, the highlight
# bar switched on only on the row the cursor is on, and no gold, since the
# songs there cannot be chosen and are drawn in 0.6 grey.
GREY60 = (0.6, 0.6, 0.6, 1.0)


def set_children(mem, obj, kids):
    array = mem.alloc(sf.DISPLAY_CHILD_STRIDE * max(len(kids), 1))
    for i, kid in enumerate(kids):
        mem.put(array + i * sf.DISPLAY_CHILD_STRIDE, "<Q", kid)
    mem.put(obj + sf.DISPLAY_CHILDREN, "<Q", array)
    mem.put(obj + sf.DISPLAY_CHILD_COUNT, "<I", len(kids))


def custom_list(cursor, songs=("Hillside Plaza", "Air Force Base", "Kanzuki Beach", "Ring of Destiny"), gold=None):
    mem = FakeMemory()
    root = display_object(mem, 0, 0, 0, WHITE)
    panel = display_object(mem, root, 300, 250, WHITE)
    title_field = text_field(mem, panel, -75, -1, ["BGM LIST"])
    listing = display_object(mem, panel, 0, 60, WHITE)
    rows, labels = [], []
    for i, song in enumerate(songs):
        row = display_object(mem, listing, 0, 43 * i, WHITE)
        bar = display_object(mem, row, 0, 0, WHITE, flags=1 if i == cursor else 0)
        holder = display_object(mem, row, 244, 0, GOLD if song == gold else GREY60)
        labels.append(text_field(mem, holder, 0, 0, [song]))
        set_children(mem, row, [bar, holder])
        set_children(mem, holder, [mem.ptr(mem.ptr(labels[-1] + sf.DOCVIEW_LISTENER) + sf.LISTENER_OWNER)])
        rows.append(row)
    set_children(mem, listing, rows)
    set_children(mem, panel, [listing])
    set_children(mem, root, [panel])
    return mem, sf.ScaleformText(mem, MODULE), labels


mem_c, reader_c, labels_c = custom_list(cursor=3)
read_c = reader_c.items()
read_c_before = custom_list(cursor=2)[1].items()
check("the row with its highlight bar on is the selected one, with no gold anywhere",
      [it.text for it in read_c if it.selected] == ["Ring of Destiny"], repr([it.text for it in read_c if it.selected]))
check("a song drawn in 0.6 grey is said to be unavailable, and its tick is not",
      sf.landed_on(read_c_before, read_c) == ["Ring of Destiny", "Unavailable"],
      repr(sf.landed_on(read_c_before, read_c)))

# Returning to the main menu, the banner takes the name of the mode you came
# from and brightens into it, passing through that same grey while it is the
# only thing selected: "TRAINING. Unavailable" as logged on 2026-09-15.
fading_banner = [item("Dengster", 1379, 53),
                 sf.TextItem("TRAINING", 799, 452, GREY60, 7, chosen=True),
                 item("ARCADE", 442, 219, GREY), item("TRAINING", 442, 699, GREY)]
check("a banner fading in is not called unavailable",
      sf.landed_on([], fading_banner) == ["TRAINING"], repr(sf.landed_on([], fading_banner)))
check("but a grey that was already there is",
      sf.landed_on(read_c_before + fading_banner, read_c) == ["Ring of Destiny", "Unavailable"],
      repr(sf.landed_on(read_c_before + fading_banner, read_c)))
_, _, _ = custom_list(cursor=None)
check("a list with no bar on selects nothing",
      not any(it.selected for it in custom_list(cursor=None)[1].items()))
check("gold in the list is trusted over the bar",
      [it.text for it in custom_list(cursor=1, gold="Kanzuki Beach")[1].items() if it.selected] == ["Kanzuki Beach"])
# Scrolling empties the rows for a moment. The list must not then be taken for
# a grid of pictures and named after the nearest text, the tab above it.
for label in labels_c:
    mem_c.put(label, "<Q", 0)
emptied = reader_c.items()
check("a list whose rows are empty mid-scroll is not named after its tab",
      not any(it.selected for it in emptied), repr([it.text for it in emptied if it.selected]))

def command_list_section(moves=(("NOUTEN WARI", "forward plus heavy punch"),), note=True):
    """A Command List section as read live: a list holding a hidden cursor and a
    row per move, each row sixteen parts of a background and a holder, the
    move's name and command in two of the holders."""
    mem = FakeMemory(size=0x41000)
    movie = display_object(mem, 0, 0, 0, WHITE)
    panel = display_object(mem, movie, 0, 0, WHITE)
    if note:
        text_field(mem, display_object(mem, panel, 317, 794, WHITE), 0, 0, [sf.COMMAND_LIST_NOTE])
    listing = display_object(mem, panel, 447, 290, WHITE)
    cursor = display_object(mem, listing, 0, 0, WHITE, flags=0)
    set_children(mem, cursor, [display_object(mem, cursor, 0, 0, WHITE)])
    rows = []
    for r, (name, command) in enumerate(moves):
        row = display_object(mem, listing, 0, 126 * r, WHITE)
        parts = []
        for p in range(16):
            part = display_object(mem, row, 0, 43 * (p - 13) if p >= 13 else 0, WHITE)
            background = display_object(mem, part, 0, 0, WHITE, flags=0)
            holder = display_object(mem, part, 0, 0, WHITE)
            if p in (13, 14):
                field = text_field(mem, holder, 0, 0, [name if p == 13 else command])
                set_children(mem, holder, [mem.ptr(mem.ptr(field + sf.DOCVIEW_LISTENER) + sf.LISTENER_OWNER)])
            set_children(mem, part, [background, holder])
            parts.append(part)
        set_children(mem, row, parts)
        rows.append(row)
    set_children(mem, listing, [cursor] + rows)
    set_children(mem, panel, [listing])
    set_children(mem, movie, [panel])
    return sf.ScaleformText(mem, MODULE).items()


single = command_list_section()
check("a Command List section of one move reads that move",
      [it.text for it in single if it.selected] == ["NOUTEN WARI", "forward plus heavy punch"],
      repr([it.text for it in single if it.selected]))
check("but only on the Command List", not any(it.selected for it in command_list_section(note=False)))

# Stage select, as logged: nothing selected, the heading drawn above, the stage
# name drawn twice, and conditions each a label and value in one text.
def stage_select(stage, temperature="77°F", weather="Clear", time_of_day="10:30", conditions=True,
                 panel_hidden=False, character_select=None):
    """`panel_hidden` marks stage select's panel hidden, as on returning from
    character select. `character_select` adds that panel with a name, shown
    or hidden by its own container."""
    mem = FakeMemory()
    movie = display_object(mem, 0, 0, 0, WHITE)
    root = display_object(mem, movie, 0, 0, WHITE, flags=0 if panel_hidden else 1)
    if character_select is not None:
        chara = display_object(mem, movie, 0, 0, WHITE, flags=1 if character_select == "shown" else 0)
        text_field(mem, display_object(mem, chara, 960, 87, WHITE), 0, 0, ["BLUE TEAM"])
    header = display_object(mem, root, 0, 100, WHITE)
    text_field(mem, header, 960, 2, ["STAGE SELECT"])
    text_field(mem, display_object(mem, header, 2, 3, WHITE), 0, 0, ["STAGE SELECT"])
    info = display_object(mem, root, 0, 500, WHITE)
    text_field(mem, display_object(mem, info, 62, 4, WHITE), 0, 0, [stage])
    row = display_object(mem, info, 0, 60, WHITE)
    if conditions:
        text_field(mem, row, 283, 2, [f"Temperature | {temperature}\r", "\r"])
        text_field(mem, row, 38, 11, [f"Weather | {weather}"])
        text_field(mem, row, 774, 11, [f"Time | {time_of_day}"])
    text_field(mem, row, 1150, 11, [stage])
    return sf.ScaleformText(mem, MODULE).items()


on_dojo = stage_select("Dojo")
on_ring = stage_select("Ring of Galaxy", temperature="?", weather="?", time_of_day="?")
check("stage select's stage is selected, not its heading",
      {it.text for it in on_dojo if it.selected} == {"Dojo"}, repr([it.text for it in on_dojo if it.selected]))
check("moving to another stage says only its name",
      sf.landed_on(on_dojo, on_ring) == ["Ring of Galaxy"], repr(sf.landed_on(on_dojo, on_ring)))
check("stage conditions read as words, unknown ones left out",
      sf.stage_details(on_dojo) == ["Temperature 77 degrees F", "Weather Clear", "Time 10:30"]
      and sf.stage_details(on_ring) == [], repr(sf.stage_details(on_dojo)))
check("without conditions it is not stage select",
      not any(it.selected for it in stage_select("Dojo", conditions=False)))
returned = stage_select("Dojo", panel_hidden=True, character_select="hidden")
check("back from character select, a panel still marked hidden is read when nothing else shows",
      {it.text for it in returned if it.selected} == {"Dojo"}
      and "BLUE TEAM" not in {it.text for it in returned}, repr([it.text for it in returned]))
covered = stage_select("Dojo", panel_hidden=True, character_select="shown")
check("but not while character select is really showing",
      [it.text for it in covered] == ["BLUE TEAM"], repr([it.text for it in covered]))

# Character select, as logged: each side's fighter name drawn once and then
# twice in layers, the heading, and a roster of pictures with nothing marking
# the cursor that memory can see. The cursor tags, 1P, 2P and CPU, sit in a
# holder beside the heading's, deeper and with more children, so while one
# tag shows the pair looks like a prompt's buttons with the tag chosen. A tile
# standing out beside the tag would name it too, by the picture grid rule.
CPU_GREY = (0.65, 0.65, 0.65, 1.0)
CPU_TAG = ("CPU", 1025, CPU_GREY)
P1_TAG = ("1P", 1531, (1.0, 1.0, 1.0, 0.4))


def character_select(p1, p2="KEN", heading="CHARACTER SELECT", costume=None, tags=(CPU_TAG,)):
    mem = FakeMemory()
    movie = display_object(mem, 0, 0, 0, WHITE)
    text_field(mem, display_object(mem, movie, 960, 87, WHITE), 0, 0, ["BLUE TEAM"])
    sides = display_object(mem, movie, 0, 0, WHITE)
    for name, x, layered_x in ((p1, 134, 166), (p2, 932, 904)):
        text_field(mem, display_object(mem, sides, x, 590, WHITE), 0, 0, [name])
        layers = display_object(mem, sides, layered_x, 619, WHITE)
        text_field(mem, layers, 0, 0, [name])
        text_field(mem, layers, 0, 0, [name])
    if costume:
        panel = display_object(mem, movie, 100, 455, WHITE)
        text_field(mem, panel, 0, 0, ["Costume"], tint=GOLD)
        text_field(mem, panel, 300, 4, [costume], tint=GOLD)
    overlay = display_object(mem, movie, 0, 0, WHITE)
    title = display_object(mem, overlay, 960, 685, WHITE, children=1)
    text_field(mem, title, 0, 0, [heading])
    cursors = display_object(mem, overlay, 0, 0, WHITE)
    roster = display_object(mem, cursors, 1400, 700, WHITE)
    tiles = []
    for i in range(6):
        tile = display_object(mem, roster, 70 * i, 0, WHITE)
        picture = display_object(mem, tile, 0, 0, WHITE if i == 2 else (0.4, 0.4, 0.4, 1.0))
        set_children(mem, tile, [picture, display_object(mem, tile, 0, 0, WHITE)])
        tiles.append(tile)
    set_children(mem, roster, tiles)
    held = [roster]
    for text, x, tint in tags:
        tag = display_object(mem, cursors, x, 843, WHITE)
        text_field(mem, tag, 0, 0, [text], tint=tint)
        held.append(tag)
    set_children(mem, cursors, held)
    set_children(mem, overlay, [title, cursors])
    set_children(mem, movie, [overlay])
    return sf.ScaleformText(mem, MODULE).items()


unrecognised = character_select("ZEKU", heading="TEAM SELECT")
check("the fake's CPU tag does get taken for a selection on a screen not recognised",
      [it.text for it in unrecognised if it.selected] == ["CPU"],
      repr([it.text for it in unrecognised if it.selected]))
on_zeku, on_kolin = character_select("ZEKU"), character_select("KOLIN", tags=(P1_TAG, CPU_TAG))
check("on character select the fighters' names are selected, not the CPU tag",
      {it.text for it in on_zeku if it.selected} == {"ZEKU", "KEN"},
      repr([it.text for it in on_zeku if it.selected]))
check("arriving says both fighters once each", sf.landed_on([], on_zeku) == ["ZEKU", "KEN"],
      repr(sf.landed_on([], on_zeku)))
check("moving through the roster says the fighter moved to",
      sf.landed_on(on_zeku, on_kolin) == ["KOLIN"], repr(sf.landed_on(on_zeku, on_kolin)))
blinked = character_select("KOLIN")
check("player one's tag blinking off says nothing",
      sf.selection_key(on_kolin) == sf.selection_key(blinked) and sf.landed_on(on_kolin, blinked) == [],
      repr(sf.landed_on(on_kolin, blinked)))
two_players = character_select("ZEKU", "CAMMY", tags=(("2P", 1181, (1.0, 1.0, 1.0, 0.4)),))
check("in a two player match the other side's move says only its fighter",
      sf.landed_on(on_zeku, two_players) == ["CAMMY"], repr(sf.landed_on(on_zeku, two_players)))
picking_cpu = character_select("ORO", "CAMMY", tags=(("CPU", 1095, WHITE),))
check("picking the CPU's fighter says the fighter without the tag",
      sf.landed_on(character_select("ORO", tags=(("CPU", 1025, WHITE),)), picking_cpu) == ["CAMMY"],
      repr(sf.landed_on(character_select("ORO", tags=(("CPU", 1025, WHITE),)), picking_cpu)))
mirror = character_select("KEN")
check("moving onto the fighter the other side has is still said",
      sf.selection_key(on_zeku) != sf.selection_key(mirror) and sf.landed_on(on_zeku, mirror) == ["KEN"],
      repr(sf.landed_on(on_zeku, mirror)))
dressing = character_select("ZEKU", costume="Kenji")
check("the costume panel after a pick still reads from its gold",
      sf.landed_on(on_zeku, dressing) == ["Costume", "Kenji"], repr(sf.landed_on(on_zeku, dressing)))

# The result screen after a Versus match, laid out as read from the game: a
# column per side holding the player, the outcome in three layers, and "Wins"
# and "Win Streak" each beside its number; below both, the two percentages,
# the fighters and "Win Ratio". Arriving, the CPU's column showed its name and
# one fading layer of LOSE, which the prompt rule took for a chosen button.
FADED = (0.51, 0.50, 0.60, 1.0)
MENU_ENTRIES = ("Play Again", "Return to Character/Stage Select", "Return to Battle Settings", "Return to Main Menu")


def _result_columns(mem, screen, heading, left, right, ratio, arriving):
    text_field(mem, display_object(mem, screen, 68, 7, WHITE), 0, 0, [heading])
    for (player, outcome, wins, streak), x in ((left, 285), (right, 1646)):
        if arriving and x < 960:
            continue
        column = display_object(mem, screen, 0, 0, WHITE)
        text_field(mem, column, x, 156, [player])
        layers = display_object(mem, column, x + 10, 231, WHITE, children=3)
        if arriving:
            text_field(mem, layers, 0, 0, [outcome], tint=FADED)
            continue
        text_field(mem, layers, 0, 0, [outcome])
        text_field(mem, layers, 0, 0, [outcome])
        text_field(mem, layers, 0, 0, [outcome], tint=(1, 1, 1, 0))
        for label, value, y in (("Wins", wins, 395), ("Win Streak", streak, 444)):
            row = display_object(mem, column, x - 160, y, WHITE)
            text_field(mem, row, 0, 0, [label + "\r", "\r"])
            text_field(mem, row, 368, 9, [str(value)])
    if not arriving:
        bottom = display_object(mem, screen, 0, 0, WHITE)
        for text, x in ratio:
            text_field(mem, bottom, x, 914, [text])
        text_field(mem, bottom, 537, 953, ["AKIRA"])
        text_field(mem, bottom, 1383, 953, ["KARIN"])
        text_field(mem, display_object(mem, display_object(mem, bottom, 0, 0, WHITE), 0, 0, WHITE),
                   878, 805, ["Win Ratio"])


def result_screen(arriving=False, left=("PLAYER 1", "WIN", 1, 1), right=("CPU", "LOSE", 0, 0),
                  ratio=(("0.00%", 632), ("100.00%", 772)), menu=None, heading="RESULT", stale=None):
    """`stale` is the previous match's (left, right, ratio), left behind whole
    in a subtree cut loose from its movie, as found after every match."""
    mem = FakeMemory(size=0x21000)
    if stale:
        old = display_object(mem, 0, 0, 0, WHITE, flags=1)
        _result_columns(mem, old, "RESULT", *stale, arriving=False)
    movie = display_object(mem, 0, 0, 0, WHITE)
    screen = display_object(mem, display_object(mem, movie, 0, 0, WHITE), 0, 0, WHITE)
    _result_columns(mem, screen, heading, left, right, ratio, arriving)
    if menu:
        menu_movie = display_object(mem, 0, 0, 0, WHITE)
        text_field(mem, menu_movie, 460, 245, ["Results Menu"])
        for i, entry in enumerate(MENU_ENTRIES):
            holder = display_object(mem, menu_movie, 460, 306 + 42 * i, GOLD if entry == menu else GREY)
            text_field(mem, holder, 0, 0, [entry])
    return sf.ScaleformText(mem, MODULE).items()


won = result_screen()
check("the result screen sums up the match",
      sf.result_summary(won) == "PLAYER 1 wins. Wins 1 to 0. Win streak 1 to 0. Win ratio 100 to 0 percent.",
      repr(sf.result_summary(won)))
lost = result_screen(left=("PLAYER 1", "LOSE", 1, 0), right=("CPU", "WIN", 2, 1),
                     ratio=(("66.67%", 632), ("33.33%", 772)))
check("player one comes first even when the other side won, and each percentage goes to the side it agrees with",
      sf.result_summary(lost) == "PLAYER 1 loses. Wins 1 to 2. Win streak 0 to 1. Win ratio 33.33 to 66.67 percent.",
      repr(sf.result_summary(lost)))
swapped = result_screen(left=("CPU", "WIN", 2, 1), right=("PLAYER 1", "LOSE", 1, 0),
                        ratio=(("33.33%", 632), ("66.67%", 772)))
check("player one comes first from the right-hand side too",
      sf.result_summary(swapped) == "PLAYER 1 loses. Wins 1 to 2. Win streak 0 to 1. Win ratio 33.33 to 66.67 percent.",
      repr(sf.result_summary(swapped)))
latest = result_screen(left=("PLAYER 1", "WIN", 3, 1), right=("CPU", "LOSE", 1, 0),
                       ratio=(("25.00%", 632), ("75.00%", 772)),
                       stale=(("PLAYER 1", "LOSE", 2, 0), ("CPU", "WIN", 1, 1), (("33.33%", 632), ("66.67%", 772))))
check("the previous match's result screen, left behind cut loose, is not shown or read",
      sf.result_summary(latest) == "PLAYER 1 wins. Wins 3 to 1. Win streak 1 to 0. Win ratio 75 to 25 percent."
      and [it.text for it in latest].count("RESULT") == 1, repr(sf.result_summary(latest)))
puzzling = result_screen(ratio=(("40.00%", 632), ("60.00%", 772)))
check("a ratio that agrees with neither side is left unsaid",
      sf.result_summary(puzzling) == "PLAYER 1 wins. Wins 1 to 0. Win streak 1 to 0.", repr(sf.result_summary(puzzling)))
arriving = result_screen(arriving=True)
check("the fake's fading LOSE does get taken for a selection on a screen not recognised",
      [it.text for it in result_screen(arriving=True, heading="RESULTS?") if it.selected] == ["LOSE"],
      repr([it.text for it in result_screen(arriving=True, heading="RESULTS?") if it.selected]))
check("while the result screen arrives, nothing on it is selected and there is no summary yet",
      not any(it.selected for it in arriving) and sf.result_summary(arriving) is None,
      repr(([it.text for it in arriving if it.selected], sf.result_summary(arriving))))
check("the result summary is only for the result screen", sf.result_summary(on_zeku) is None
      and sf.result_summary(on_dojo) is None)

# Arcade's choice of next opponent, as recorded: two cards beside NEXT STAGE,
# the one you are on with its name, REWARD and amount in gold, the other in
# 0.27 grey, both under a container whose alpha is zero and whose bounds are
# empty while the cards are plainly on screen.
def opponent_cards(on, empty_bounds=True):
    mem = FakeMemory(size=0x21000)
    movie = display_object(mem, 0, 0, 0, WHITE)
    panel = display_object(mem, movie, 0, 0, WHITE)
    text_field(mem, display_object(mem, panel, 240, 660, WHITE), 0, 0, ["NEXT STAGE"])
    cards = display_object(mem, panel, 1146, 412, (1.0, 1.0, 1.0, 0.0), bounds=not empty_bounds)
    holder = display_object(mem, cards, 0, 0, WHITE)
    for i, (name, reward) in enumerate((("POISON", "16850"), ("ABIGAIL", "15070"))):
        card = display_object(mem, holder, 0, 152 * i, WHITE)
        tint = GOLD if name == on else GREY
        for text, x, y in ((name, 46, 40), ("REWARD", 109, 99), (reward, 260, 99)):
            text_field(mem, display_object(mem, card, x, y, tint), 0, 0, [text])
    return sf.ScaleformText(mem, MODULE).items()


on_poison, on_abigail = opponent_cards("POISON"), opponent_cards("ABIGAIL")
check("a zero alpha on a node with empty bounds does not hide what is under it",
      "POISON" in [it.text for it in on_poison] and "NEXT STAGE" in [it.text for it in on_poison])
check("a zero alpha on a node with bounds still does",
      [it.text for it in opponent_cards("POISON", empty_bounds=False)] == ["NEXT STAGE"],
      repr([it.text for it in opponent_cards("POISON", empty_bounds=False)]))
check("the opponent card you move to is read by its gold",
      sf.landed_on(on_poison, on_abigail) == ["ABIGAIL", "REWARD", "15070"], repr(sf.landed_on(on_poison, on_abigail)))


def arcade_result(marker):
    mem = FakeMemory()
    movie = display_object(mem, 0, 0, 0, WHITE)
    screen = display_object(mem, movie, 0, 0, WHITE)
    text_field(mem, display_object(mem, screen, 68, 7, WHITE), 0, 0, ["RESULT"])
    column = display_object(mem, screen, 0, 0, WHITE)
    text_field(mem, column, 259, 156, ["PLAYER 1"])
    text_field(mem, display_object(mem, column, 272, 231, WHITE), 0, 0, ["WIN"])
    text_field(mem, display_object(mem, display_object(mem, 0, 0, 0, WHITE), 240, 660, WHITE), 0, 0, [marker])
    return sf.ScaleformText(mem, MODULE).items()


def final_offer(marker="FINAL STAGE", card_texts=(("SAGAT", 46, 40), ("REWARD", 109, 99), ("16620", 260, 99))):
    """Arcade's result screen before the final stage, as logged: SAGAT's card gold
    in the second slot, the card at alpha zero with bounds, under the container
    at alpha zero without."""
    mem = FakeMemory(size=0x21000)
    movie = display_object(mem, 0, 0, 0, WHITE)
    screen = display_object(mem, movie, 0, 0, WHITE)
    text_field(mem, display_object(mem, screen, 68, 7, WHITE), 0, 0, ["RESULT"])
    column = display_object(mem, screen, 0, 0, WHITE)
    text_field(mem, column, 259, 156, ["PLAYER 1"])
    text_field(mem, display_object(mem, column, 272, 231, WHITE), 0, 0, ["WIN"])
    offer = display_object(mem, 0, 0, 0, WHITE)
    panel = display_object(mem, offer, 0, 0, WHITE)
    text_field(mem, display_object(mem, panel, 240, 660, WHITE), 0, 0, [marker])
    cards = display_object(mem, panel, 1146, 412, (1.0, 1.0, 1.0, 0.0), bounds=False)
    holder = display_object(mem, cards, 0, 0, WHITE, bounds=False)
    card = display_object(mem, holder, 0, 156, (1.0, 1.0, 1.0, 0.0))
    for text, x, y in card_texts:
        text_field(mem, display_object(mem, card, x, y, GOLD), 0, 0, [text])
    return sf.ScaleformText(mem, MODULE).items()


final = final_offer()
check("before the final stage its one opponent's card counts as showing, gold",
      [it.text for it in final if it.selected] == ["SAGAT", "REWARD", "16620"],
      repr([it.text for it in final if it.selected]))
check("a card faded out beside NEXT STAGE stays hidden",
      not any(it.text == "SAGAT" for it in final_offer("NEXT STAGE")))
# The bonus stage's card, offered under NEXT STAGE on 2026-09-16, was faded
# the same way and said nothing.
bonus = final_offer("NEXT STAGE", (("BONUS STAGE", 46, 40), ("PERFECT", 109, 99), ("10000", 260, 99),
                                   ("Normal", 466, 99)))
check("the bonus stage's card beside NEXT STAGE counts as showing, gold",
      [it.text for it in bonus if it.selected] == ["BONUS STAGE", "PERFECT", "10000", "Normal"],
      repr([it.text for it in bonus if it.selected]))
check("and arriving on it says it", sf.landed_on([], bonus) == ["BONUS STAGE", "PERFECT", "10000", "Normal"],
      repr(sf.landed_on([], bonus)))
def ending(caption="The young challenger Ryu stands before the Muay Thai emperor, Sagat.\r",
           more=("When all is said and done, the emperor is left with a deep wound in his chest, and within his heart.",),
           title="SFI Ryu", extra=None, caption_at=(220, 868)):
    """An Arcade ending as read from the game: title and caption in one panel, nothing else."""
    mem = FakeMemory()
    movie = display_object(mem, 0, 0, 0, WHITE)
    panel = display_object(mem, display_object(mem, movie, 0, 0, WHITE), 0, 0, WHITE)
    text_field(mem, display_object(mem, panel, 160, 780, WHITE), 0, 0, [title])
    text_field(mem, display_object(mem, panel, *caption_at, WHITE), 0, 0, [caption, *more])
    if extra:
        text_field(mem, display_object(mem, movie, 317, 946, WHITE), 0, 0, [extra])
    return sf.ScaleformText(mem, MODULE).items()


ryu_ending = ending()
check("an Arcade ending reads its fighter and caption as one sentence, without the path's game",
      sf.ending_summary(ryu_ending) == "Ryu. The young challenger Ryu stands before the Muay Thai emperor, Sagat. "
      "When all is said and done, the emperor is left with a deep wound in his chest, and within his heart.",
      repr(sf.ending_summary(ryu_ending)))
check("every path's game is left out of the title",
      all(sf.ending_summary(ending(title=f"{game} Zeku")).startswith("Zeku. The young")
          for game in ("SFI", "SFII", "SFIII", "SFIV", "SFV")),
      repr([sf.ending_summary(ending(title=f"{game} Zeku"))[:12] for game in ("SFI", "SFII", "SFIII", "SFIV", "SFV")]))
check("the main menu's description line at the foot of the screen is not an ending",
      sf.ending_summary(ending(title="Top User", caption_at=(110, 992))) is None)
check("a third text on screen means it is not an ending",
      sf.ending_summary(ending(extra="Fight Request OFF")) is None)
PATH_STORY = ("Launched in August 1987, this is the game that started the Street Fighter legacy.\r", "\r",
              "Story Chronological Order: 1\r",
              "A young Ryu and Ken test the fruits of their training against the strongest fighters in the world.")


def path_select(on="STREET FIGHTER I", prompt="Please select a path. Your best score can be recorded."):
    """Arcade's path select as read live: its movie's top node at alpha zero, the
    chosen path's story beside the list, the description line in a movie of its own."""
    mem = FakeMemory(size=0x21000)
    movie = display_object(mem, 0, 0, 0, WHITE)
    top = display_object(mem, movie, 0, 0, (1.0, 1.0, 1.0, 0.0), flags=sf.MOVIE_ROOT_FLAGS | 1)
    text_field(mem, display_object(mem, top, 1231, 618, WHITE), 0, 0, list(PATH_STORY))
    listing = display_object(mem, top, 0, 0, (1.0, 1.0, 1.0, 0.0), bounds=False)
    for i, (name, battles) in enumerate((("STREET FIGHTER I", 4), ("STREET FIGHTER II", 8))):
        row = display_object(mem, listing, 198, 175 + 125 * i, WHITE)
        tint = GOLD if name == on else GREY
        text_field(mem, display_object(mem, row, 0, 0, tint), 0, 0, [name])
        text_field(mem, display_object(mem, row, 53, 49, tint), 0, 0, [f"NO. OF BATTLES: {battles}"])
    footer_movie = display_object(mem, 0, 0, 0, WHITE)
    text_field(mem, display_object(mem, footer_movie, 110, 992, WHITE), 0, 0, [prompt])
    return sf.ScaleformText(mem, MODULE).items()


check("Arcade's path select reads under its movie's zero alpha, as a gold menu",
      sf.landed_on(path_select(), path_select("STREET FIGHTER II")) == ["STREET FIGHTER II", "NO. OF BATTLES: 8"],
      repr(sf.landed_on(path_select(), path_select("STREET FIGHTER II"))))
from sfv_access.memory_narration import phrase as _phrase  # noqa: E402

check("the chosen path's story is there for the read key, line by line",
      _phrase(["STREET FIGHTER I"] + sf.path_story(path_select())) ==
      "STREET FIGHTER I. Launched in August 1987, this is the game that started the Street Fighter legacy. "
      "Story Chronological Order: 1. A young Ryu and Ken test the fruits of their training against the strongest "
      "fighters in the world.", repr(sf.path_story(path_select())))
check("no story away from path select", sf.path_story(ryu_ending) == [] and sf.path_story(on_story) == [])
check("without its description line, a movie at zero alpha stays hidden",
      [it.text for it in path_select(prompt="Change the battle settings.")] == ["Change the battle settings."],
      repr([it.text for it in path_select(prompt="Change the battle settings.")]))
SURVIVAL_ROWS = (("CHUN-LI", "CAMMY"), ("NASH", "M. BISON"), ("VEGA", "BIRDIE"), ("KARIN", "R. MIKA"),
                 ("ZANGIEF", "DHALSIM"))


def fighter_list(cursor="ZANGIEF", faded=("ZANGIEF",), rows=SURVIVAL_ROWS, elsewhere=False):
    """Survival's fighter list as recorded on 2026-09-30, just scrolled down a row:
    two columns of cells, each a name and its score under a holder, the cursor's
    cell gold. The cells in `faded` hold alpha zero with bounds, as the cell the
    list had scrolled to did for as long as the cursor stayed. With `elsewhere`
    the faded cells sit in a movie of their own."""
    mem = FakeMemory(size=0x21000)
    movie = display_object(mem, 0, 0, 0, WHITE)
    listing = display_object(mem, display_object(mem, movie, 0, 0, WHITE), 0, 0, WHITE)
    other = display_object(mem, display_object(mem, 0, 0, 0, WHITE), 0, 0, WHITE)
    text_field(mem, display_object(mem, movie, 157, 199, GOLD), 0, 0, ["EASY"])
    for i, pair in enumerate(rows):
        for j, name in enumerate(pair):
            fade = name in faded
            row = display_object(mem, other if fade and elsewhere else listing, 0, 156 + 154 * i, WHITE)
            cell = display_object(mem, row, 646 + 636 * j, 0, (1.0, 1.0, 1.0, 0.0 if fade else 1.0))
            holder = display_object(mem, cell, 0, 0, GOLD if name == cursor else GREY)
            text_field(mem, holder, 0, 0, [name])
            text_field(mem, holder, 0, 64, [f"SCORE {1000 + 10 * i + j} "])
    return sf.ScaleformText(mem, MODULE)


cursor_list = fighter_list()
scrolled = cursor_list.items()
check("a fighter list's cell scrolled to, held at alpha zero under the cursor, counts as showing",
      [it.text.strip() for it in scrolled if it.selected and it.text.strip() != "EASY"] == ["ZANGIEF", "SCORE 1040"],
      repr([it.text.strip() for it in scrolled if it.selected]))
on_karin = fighter_list("KARIN", faded=()).items()
check("and moving down onto it says it", [t.strip() for t in sf.landed_on(on_karin, scrolled)]
      == ["ZANGIEF", "SCORE 1040"], repr(sf.landed_on(on_karin, scrolled)))
both_faded = fighter_list(faded=("ZANGIEF", "DHALSIM")).items()
check("its neighbour fading in beside it stays hidden until it has",
      "DHALSIM" not in [it.text for it in both_faded] and "ZANGIEF" in [it.text for it in both_faded])
check("with too few fighters showing it is not taken for a list",
      "ZANGIEF" not in [it.text for it in fighter_list(rows=SURVIVAL_ROWS[3:]).items()])
# General Story's chapters, as read on 2026-10-05: one column of rows, the
# cursor's scrolled in at alpha zero; no fighters' names in it.
chapter_rows = (("14", "Personal Intent"), ("15", "Confrontation"), ("16", "Turning Point"), ("17", "100%"),
                ("18", "Last Mission"))
chapters = fighter_list(cursor="18", faded=("18",), rows=chapter_rows).items()
check("a list of chapters' scrolled-to row counts as showing too",
      [it.text.strip() for it in chapters if it.selected and it.text != "EASY"] == ["18", "SCORE 1040"],
      repr([it.text for it in chapters if it.selected]))
check("a gold fighter faded in another movie stays hidden",
      "ZANGIEF" not in [it.text for it in fighter_list(elsewhere=True).items()])
check("a grey fighter faded in the list stays hidden",
      "ZANGIEF" not in [it.text for it in fighter_list(cursor="KARIN").items()])
# The cell read in two goes, its score in a block not walked yet: the name
# was said, then the score alone, cutting the name off (2026-09-30).
name_first = [it for it in scrolled if not it.text.startswith("SCORE 1040")]
check("a fighter's score arriving a read after the name says the name again with it",
      [t.strip() for t in sf.landed_on(name_first, scrolled)] == ["ZANGIEF", "SCORE 1040"],
      repr(sf.landed_on(name_first, scrolled)))
# Moving up Trials' fighter list scrolls a row in where the last one was: the
# new fighter's "10/10" sat exactly where the last one's had (2026-10-04).
laura = [sf.TextItem("LAURA", 1280, 186, GOLD, 6, chain=(51, 52, 53, 98, 99)),
         sf.TextItem("10/10", 1536, 241, GOLD, 6, chain=(54, 55, 53, 98, 99))]
dhalsim = [sf.TextItem("DHALSIM", 1280, 186, GOLD, 6, chain=(61, 62, 63, 98, 99)),
           sf.TextItem("10/10", 1536, 241, GOLD, 6, chain=(64, 65, 63, 98, 99))]
check("a fighter scrolled in where the last was is said with their whole cell",
      sf.landed_on(laura, dhalsim) == ["DHALSIM", "10/10"], repr(sf.landed_on(laura, dhalsim)))
player_one = sf.TextItem("KEN", 300, 900, GOLD, 5, chain=(11, 12, 13, 99))
player_two = sf.TextItem("RYU", 1600, 900, GOLD, 5, chain=(21, 22, 23, 99))
check("another fighter lit in a cell of their own is said alone",
      sf.landed_on([player_one], [player_one, player_two]) == ["RYU"],
      repr(sf.landed_on([player_one], [player_one, player_two])))
volume = sf.TextItem("BGM Volume", 300, 400, GOLD, 5, chain=(31, 32, 33, 99))
level = [sf.TextItem(v, 900, 400, GOLD, 5, chain=(41, 32, 33, 99)) for v in ("4", "5")]
check("a setting's new value beside its label is said alone",
      sf.landed_on([volume, level[0]], [volume, level[1]]) == ["5"],
      repr(sf.landed_on([volume, level[0]], [volume, level[1]])))
on_karin_reader = fighter_list("KARIN", faded=())
on_karin_reader.items(quick=True)
check("a quick read with a new selection brings the block walk forward", on_karin_reader._refresh_now.is_set())
on_karin_reader._refresh_now.clear()
on_karin_reader.items(quick=True)
check("the same selection again does not", not on_karin_reader._refresh_now.is_set())
on_karin_reader.pm, on_karin_reader._scaleform_pages = fighter_list("ZANGIEF", faded=()).pm, None
on_karin_reader.items(quick=True)
check("moving on does", on_karin_reader._refresh_now.is_set())
walker = fighter_list()
walks = []
_refresh_pages = walker.refresh_pages


def counted_refresh_pages():
    walks.append(time.monotonic())
    _refresh_pages()


walker.refresh_pages = counted_refresh_pages
walker_stop = threading.Event()
walker.keep_pages_current(walker_stop, interval=30.0)
time.sleep(0.3)
before_wake = len(walks)
walker.refresh_soon()
time.sleep(0.5)
check("asking for a walk soon walks without waiting out the interval", len(walks) == before_wake + 1,
      f"{before_wake} walks, then {len(walks)}")
walker_stop.set()
walker.refresh_soon()


class GappedMemory(FakeMemory):
    """Blocks as Windows hands them out: the first found by the last walk, then
    more made since in the free stretch that walk noted, each 0x11000 at the
    start of a 128 KB slot of its own, the 0xF000 after it free but too small
    to use, and slots between new blocks sometimes left free."""

    SLOT, END = 0x20000, HEAP + 0xA0000

    def __init__(self):
        super().__init__(size=0x91000)
        self.made: set[int] = set()

    def regions_and_gaps(self, max_size, min_gap):
        return [Region(HEAP, 0x11000, 0x04)], [[HEAP + self.SLOT, self.END]]

    def query(self, address):
        slot = (address - HEAP) // self.SLOT
        block = HEAP + slot * self.SLOT
        if slot in self.made:
            if address < block + 0x11000:
                return block, 0x11000, 0x1000, 0x04
            return block + 0x11000, 0xF000, 0x10000, 0x01
        nxt = min([HEAP + k * self.SLOT for k in self.made if k > slot] + [self.END])
        return address, nxt - address, 0x10000, 0x01


gapped = GappedMemory()
gapped_root = display_object(gapped, 0, 0, 0, WHITE)
text_field(gapped, gapped_root, 100, 100, ["FIRST"])
for k, word in ((1, "SECOND"), (2, "THIRD"), (4, "FOURTH")):
    gapped.top = k * GappedMemory.SLOT + 0x100
    text_field(gapped, gapped_root, 100, 100 + 100 * k, [word])
gapped_reader = sf.ScaleformText(gapped, MODULE)
gapped_reader.refresh_pages()


def gapped_texts():
    return [it.text for it in gapped_reader.items(quick=True)]


check("a quick read sweeps only the blocks the last walk found", gapped_texts() == ["FIRST"], repr(gapped_texts()))
gapped.made = {1}
check("a block made since, in a free stretch that walk noted, is read without another walk",
      gapped_texts() == ["FIRST", "SECOND"], repr(gapped_texts()))
gapped.made = {1, 2}
check("and so is the next, past the first one's unusable free tail",
      gapped_texts() == ["FIRST", "SECOND", "THIRD"], repr(gapped_texts()))
gapped.made = {1, 2, 4}
check("and one past free space Windows left between them",
      gapped_texts() == ["FIRST", "SECOND", "THIRD", "FOURTH"], repr(gapped_texts()))
check("all are kept on the block list", len(gapped_reader._scaleform_pages) == 4)
check("the next look starts at the free space still big enough for a block",
      gapped_reader._gaps == [[HEAP + 3 * GappedMemory.SLOT, GappedMemory.END]], repr(gapped_reader._gaps))
reads: dict[int, int] = {}
_read_node = cursor_list._read_node


def counted_read_node(obj):
    reads[obj] = reads.get(obj, 0) + 1
    return _read_node(obj)


cursor_list._read_node = counted_read_node
cursor_list.items()
check("a pass reads each object's render node once, however many texts share it",
      reads and max(reads.values()) == 1, f"most reads of one object {max(reads.values(), default=0)}")
check("and forgets them after the pass", cursor_list._pass.nodes is None and cursor_list._pass.parents is None)
artwork = [item("Special Artwork: BENGUS", 160, 911)]
check("an unlocked picture's credit alone on screen is read",
      sf.screen_summary(artwork) == (True, "Special Artwork: BENGUS"), repr(sf.screen_summary(artwork)))
check("other text alone on screen is not",
      sf.ending_summary([item("FINAL STAGE", 660, 660)]) is None
      and sf.ending_summary([item("Artwork by nobody the game knows", 160, 911)]) is None)
check("Arcade's result screen before the final stage says so",
      sf.screen_summary(arcade_result("FINAL STAGE")) == (True, "FINAL STAGE")
      and sf.screen_summary(arcade_result("NEXT STAGE")) == (True, None),
      repr((sf.screen_summary(arcade_result("FINAL STAGE")), sf.screen_summary(arcade_result("NEXT STAGE")))))

# The VS screen before a fight, as recorded: one panel holding both names,
# each side's V-Skill and V-TRIGGER label and value, and the stage's name.
def versus_screen(left="ZEKU", right="ABIGAIL", heading=None, gold=False,
                  versions=("I - HUNGABEE", "I - MAX POWER"), stage="Metro City Bay Area",
                  players=None):
    mem = FakeMemory(size=0x21000)
    movie = display_object(mem, 0, 0, 0, WHITE)
    panel = display_object(mem, display_object(mem, movie, 0, 0, WHITE), 0, 0, WHITE)
    if heading:
        text_field(mem, display_object(mem, panel, 960, 524, WHITE), 0, 0, [heading])
    for name, x, values in ((left, 96, ("I - FUKURO", "I - BUSHINRYU SHINGEKIKO")),
                            (right, 1324, versions)):
        side = display_object(mem, panel, x, 619, WHITE)
        text_field(mem, side, 0, 0, [name])
        layers = display_object(mem, side, 2, 2, WHITE)
        text_field(mem, layers, 0, 0, [name])
        text_field(mem, layers, 0, 0, [name])
        for i, (label, value) in enumerate(zip(("V-Skill", "V-TRIGGER"), values)):
            row = display_object(mem, panel, x, 702 + 52 * i, WHITE)
            text_field(mem, row, 185, 0, [label], tint=GOLD if gold and i == 0 and x < 960 else WHITE)
            text_field(mem, row, 0, -4, [value], tint=GOLD if gold and i == 0 and x < 960 else WHITE)
    if players:
        # Online, each side's Fighter ID sits under the fighter.
        for who, x in zip(players, (586, 1770)):
            text_field(mem, panel, x, 901, [who])
    if stage:
        text_field(mem, panel, 644, 979, [stage])
    return sf.ScaleformText(mem, MODULE).items()


versus = versus_screen()
check("the VS screen says the opponent on the right, their version numbers and the stage",
      sf.versus_summary(versus) == "Opponent, ABIGAIL, V-Skill 1, V-Trigger 1. Metro City Bay Area.",
      repr(sf.versus_summary(versus)))
birdie = versus_screen(right="BIRDIE", versions=("II - CHEWING TIME", "II - BIRDIE TIME"), stage="Union Station")
check("second versions are said as 2",
      sf.versus_summary(birdie) == "Opponent, BIRDIE, V-Skill 2, V-Trigger 2. Union Station.", repr(sf.versus_summary(birdie)))
check("a stage the game has no such string for is left out",
      sf.versus_summary(versus_screen(stage="Dengster")) == "Opponent, ABIGAIL, V-Skill 1, V-Trigger 1.",
      repr(sf.versus_summary(versus_screen(stage="Dengster"))))
check("version select, with its heading and gold, is not the VS screen",
      sf.versus_summary(versus_screen(heading="VERSION SELECT", gold=True)) is None)
check("a mirror match still names the opponent", sf.versus_summary(versus_screen(right="ZEKU")).startswith("Opponent, ZEKU,"),
      repr(sf.versus_summary(versus_screen(right="ZEKU"))))

# A screen being torn down: an object whose child list points at garbage that
# does not name it as parent, and claims a great many entries.
gmem = FakeMemory(size=0x40000 + 0x1000)
groot = display_object(gmem, 0, 0, 0, WHITE)
real = display_object(gmem, groot, 0, 0, WHITE)
stray = display_object(gmem, 0, 0, 0, WHITE)          # parent is not groot
junk = gmem.alloc(16 * 2000)
for i in range(2000):
    gmem.put(junk + i * 16, "<Q", stray if i % 2 else real)
gmem.put(groot + sf.DISPLAY_CHILDREN, "<Q", junk)
gmem.put(groot + sf.DISPLAY_CHILD_COUNT, "<I", 2000)
greader = sf.ScaleformText(gmem, MODULE)
check("children that do not name their parent are dropped",
      set(greader.children(groot)) == {real}, repr(len(greader.children(groot))))
import time as _time  # noqa: E402
endless = lambda obj: [obj * 2 + 8, obj * 2 + 16]     # a tree that never ends
started = _time.monotonic()
sf.find_grids(endless, {16}, limit=10**9, seconds=0.05)
check("the grid walk stops at its time limit", _time.monotonic() - started < 0.5)

# The narrator the mod and the watch mode share, fed readings as they arrive.
from sfv_access import memory_narration as mn  # noqa: E402


def narrate(readings):
    """Run (time, items) readings through a narrator; return what it said, with times."""
    narrator = mn.Narrator()
    out = []
    for now, items in readings:
        said = narrator.step(items, now)
        if said:
            out.append((now, said))
    return out


question = "Are you sure you want to close the application?"
gap = [it for it in on_yes if it.text.strip() not in ("Yes", "No")]
said = narrate([
    (0.0, menu_only), (0.3, menu_only),        # the menu behind, settling on its description
    (0.4, question_first), (0.5, on_no),       # the question shows a beat before the buttons
    (0.6, gap), (0.9, gap),                    # between answers, longer than the settle time
    (1.0, on_yes), (1.1, gap), (1.15, on_no), (1.2, on_no),
])
check("a prompt reads its question once, then each answer as it is reached",
      [s for _, s in said] == ["The application will close.", f"{question} No", "Yes", "No"], repr(said))

arcade_mid = main_menu("Fighting Chance", "The application will close.")   # description first
said = narrate([(0.0, on_arcade), (1.0, arcade_mid), (1.05, on_exit), (1.25, on_exit), (1.3, on_exit)])
check("an icon waits for its name to arrive, then says it once",
      [s for _, s in said] == ["ARCADE", "EXIT"], repr(said))
check("the name is not said before the settle time",
      all(now >= 1.0 + mn.SETTLE for now, s in said if s == "EXIT"), repr(said))
check("idling on one entry says nothing more", narrate([(0, on_story), (1, on_story), (2, on_story)])
      == [(0, "STORY")])
said = narrate([(0.0, on_zeku), (0.1, on_kolin), (0.2, blinked), (0.3, on_kolin), (0.6, blinked),
                (0.7, on_zeku), (0.8, mirror)])
check("moving through the roster says each fighter as it is reached, and the tag's blinking nothing",
      [s for _, s in said] == ["ZEKU. KEN", "KOLIN", "ZEKU", "KEN"], repr(said))
said = narrate([(0.0, arriving), (0.3, arriving), (0.5, won), (0.8, won), (0.95, won),
                (1.0, result_screen(menu="Play Again")),
                (1.3, result_screen(menu=MENU_ENTRIES[1])), (1.6, result_screen(menu=MENU_ENTRIES[1]))])
def picture_field(mem, parent, x, y, pieces):
    """A text field whose paragraph draws pictures in place of spaces, laid out as
    read from a trial: format runs of start, length and TextFormat, a picture's
    format pointing at an image description whose tagged URL names it."""
    docview = text_field(mem, parent, x, y, [""])
    styled = mem.ptr(docview + sf.DOCVIEW_TEXT)
    para = mem.ptr(mem.ptr(styled + sf.TEXT_PARAGRAPHS))
    text, runs = "", []
    for kind, value in pieces:
        fmt = mem.alloc(0x50)
        if kind == "picture":
            url = f"img:///Game/CommonAsset/TaggedImages/{value}.{value}".encode("ascii")
            data = mem.alloc(sf.STRING_CHARS + len(url) + 1)
            mem.put(data, "<Q", len(url) | 1 << 63)
            mem.buf[data - HEAP + sf.STRING_CHARS:data - HEAP + sf.STRING_CHARS + len(url)] = url
            desc = mem.alloc(0x60)
            mem.put(desc + sf.IMAGE_URL, "<Q", data | 1)
            mem.put(fmt + sf.FORMAT_IMAGE, "<Q", desc)
            value = " "
        runs.append((len(text), len(value), fmt))
        text += value
    encoded = (text + "\0").encode("utf-16-le")
    chars = mem.alloc(len(encoded))
    mem.buf[chars - HEAP:chars - HEAP + len(encoded)] = encoded
    array = mem.alloc(sf.RUN_STRIDE * len(runs))
    for i, (start, length, fmt) in enumerate(runs):
        last = i == len(runs) - 1
        mem.put(array + i * sf.RUN_STRIDE, "<QQQ", start, length + (1 if last else 0), fmt)
    mem.put(para, "<QQ", chars, len(text) + 1)
    mem.put(para + sf.PARAGRAPH_RUNS, "<QQ", array, len(runs))
    return docview


pmem = FakeMemory()
proot = display_object(pmem, 0, 0, 0, WHITE)
picture_steps = [
    [("text", "(STANDING) H"), ("picture", "punch_h"), ("text", " (COUNTER)")],
    [("picture", "cmd_2"), ("picture", "cmd_2"), ("picture", "plus"), ("picture", "punch"), ("picture", "punch")],
    [("text", "(STANDING) M"), ("picture", "punch_m"), ("picture", "next"), ("text", "H"), ("picture", "punch_h")],
    [("picture", "cmd_236"), ("picture", "plus"), ("picture", "kick"), ("picture", "kick")],
    [("picture", "cmd_623"), ("picture", "plus"), ("picture", "kick_l")],
    [("picture", "button_start"), ("text", " Fighter Profile")],
]
for n, pieces in enumerate(picture_steps):
    picture_field(pmem, display_object(pmem, proot, 134, 340 + 48 * n, WHITE), 0, 0, pieces)
preader = sf.ScaleformText(pmem, MODULE)
read_steps = [it.text for it in preader.items()]
check("command pictures inside text are put into words, as in the trial read live",
      read_steps == ["heavy punch (COUNTER)", "down, down plus punch punch",
                     "medium punch, heavy punch", "quarter circle forward plus kick kick",
                     "forward, down, down forward plus light kick", "  Fighter Profile"], repr(read_steps))
example = ", ".join(sf.describe_inputs(step) for step in (
    [("picture", "punch_h")],
    [("picture", "cmd_236"), ("picture", "plus"), ("picture", "kick"), ("picture", "kick")],
    [("picture", "cmd_2"), ("picture", "cmd_2"), ("picture", "plus"), ("picture", "punch_h")]))
check("combos read in the user's own notation",
      example == "heavy punch, quarter circle forward plus kick kick, down, down plus heavy punch", repr(example))
linked = sf.describe_inputs([("text", "(CROUCH) M"), ("picture", "punch_m"), ("picture", "next"),
                             ("text", "(JUMP) H"), ("picture", "punch_h"), ("picture", "next"),
                             ("picture", "punch"), ("picture", "next"), ("picture", "punch")])
together = [sf.describe_inputs(p) for p in (
    [("picture", "punch_h"), ("picture", "kick_h"), ("text", " (V-TRIGGER ATTACK)")],
    [("text", "(NEAR OPPONENT) "), ("picture", "cmd_5"), ("text", " OR "), ("picture", "cmd_6"), ("picture", "plus"),
     ("picture", "punch_l"), ("picture", "kick_l")])]
check("different buttons side by side are pressed together, with plus between them",
      together == ["heavy punch plus heavy kick (V-TRIGGER ATTACK)",
                   "(NEAR OPPONENT) neutral OR forward plus light punch plus light kick"], repr(together))
kagerou = sf.describe_inputs([("picture", "punch_h"), ("picture", "next"), ("picture", "punch_h"),
                              ("picture", "next"), ("picture", "punch_m"), ("picture", "kick_m")])
charges = [sf.describe_inputs(p) for p in (
    [("picture", "cmd_4c"), ("picture", "cmd_6"), ("picture", "plus"), ("picture", "punch")],
    [("picture", "cmd_2c"), ("picture", "cmd_8"), ("picture", "plus"), ("picture", "kick")])]
check("a button pressed rapidly is said so, as in E. Honda's Hundred Hand Slap",
      sf.describe_inputs([("picture", "punch"), ("picture", "rapid")]) == "punch rapidly",
      repr(sf.describe_inputs([("picture", "punch"), ("picture", "rapid")])))
check("the full circle arrow is said, as in Zangief's Screw Pile Driver",
      sf.describe_inputs([("text", "(NEAR OPPONENT)"), ("picture", "cmd_0"), ("picture", "plus"), ("picture", "punch")])
      == "(NEAR OPPONENT) full circle plus punch")
check("a charge is said as holding the direction, as in Guile's Sonic Boom and Somersault Kick",
      charges == ["hold back, forward plus punch", "hold down, up plus kick"], repr(charges))
check("the user's KAGEROU example", kagerou == "heavy punch, heavy punch, medium punch plus medium kick",
      repr(kagerou))
check("the arrow meaning then is only a comma, crouch is down plus and jump stays jump",
      linked == "down plus medium punch, jump heavy punch, punch, punch", repr(linked))
logged_trial = ", ".join(sf.describe_inputs(step) for step in (
    [("text", "(JUMP) H"), ("picture", "punch_h")], [("text", "(CROUCH) H"), ("picture", "punch_h")],
    [("text", " M"), ("picture", "punch_m")], [("text", " H"), ("picture", "punch_h")]))
check("the second trial logged, '(JUMP) H', '(CROUCH) H', ' M', ' H', in the user's words",
      logged_trial == "jump heavy punch, down plus heavy punch, medium punch, heavy punch", repr(logged_trial))
check("a picture with no words is left as the game's space, and noted",
      preader.unknown_pictures == {"button_start"}, repr(preader.unknown_pictures))
RED = (1.0, 0.4, 0.3, 0.5)
LANDED = (1.0, 0.8, 0.0, 0.5)
ZEKU_STEPS = ["Standing Hard Punch (COUNTER)", "SHUKUMYO", "BUSHIN SOUKOSOU", "EX BUSHIN SHO", "H HOZANTO",
              "SHUKUMYO", "EX BUSHIN GRAM - KOKU"]


def trial(landed=0, notice=False, pause=None, steps=ZEKU_STEPS):
    """A trial as logged: each step white (or yellow once landed) over two red layers,
    some layers marked by the prompt rule, as the log showed."""
    out = [item("PLAYER 1", 167, 90)]
    for n, text in enumerate(steps):
        y = 340 + 48 * n
        out.append(sf.TextItem(text, 134, y, LANDED if n < landed else WHITE, 7, chosen=n % 2 == 1))
        out += [item(text, 134, y, RED), item(text, 134, y, RED)]
    if notice:
        out.append(item("Restart Battle", 95, 900))
    if pause:
        out += [item(entry, 410, 311 + 42 * i, GOLD if entry == pause else GREY)
                for i, entry in enumerate(("Try Again", "View Challenge Demonstration"))]
    sf.mark_trial(out)
    return out


check("a trial's steps are said in order joined by commas, a repeated move each time",
      sf.trial_summary(trial()) == "Standing Hard Punch (COUNTER), SHUKUMYO, BUSHIN SOUKOSOU, "
      "EX BUSHIN SHO, H HOZANTO, SHUKUMYO, EX BUSHIN GRAM - KOKU.", repr(sf.trial_summary(trial())))
check("a trial's step layers are never selected", not any(it.selected for it in trial(landed=3)))
check("no trial away from one", sf.trial_summary(on_story) is None and sf.trial_summary(versus) is None)
LIST = sf.trial_summary(trial())
attempts = narrate([(0.0, trial()), (0.5, trial()), (1.0, trial(landed=2)), (1.5, trial(landed=4)),
                    (2.0, trial()), (2.5, trial(notice=True)), (3.0, trial(notice=True)), (3.5, trial()),
                    (4.0, trial(notice=True)), (9.0, trial(pause="Try Again")), (9.5, trial(landed=1)),
                    (10.0, trial(landed=1))])
check("a trial is said once, not while steps land or reset, and again on each restart and Try Again",
      [s for _, s in attempts] == [LIST, LIST, "Try Again", LIST], repr([(t, s[:20]) for t, s in attempts]))
def extra_battle(panel=True, title="[Quick & Immovable]  Get the Crossover Costume! [2]",
                 remaining="(19:55 remaining)", fee="2000 FM", reward="\"Forest\" Gem, 100 EXP"):
    """Extra Battle's event panel as read live, beside the gold BEGIN BATTLE."""
    menu = sf.TextItem("Extra Battle", 157, 331, GOLD, 5, chain=(1, 2, 90, 99))
    button = sf.TextItem("BEGIN BATTLE", 756, 796, GOLD, 5, chain=(3, 4, 91, 99))
    out = [menu, button]
    if panel:
        rows = [(title, 258, 219),
                ("START", 312, 285), ("Sep 7, 2026, 10:00:00 PM", 495, 285),
                ("DEADLINE", 312, 311), ("Sep 14, 2026, 9:00:00 PM", 495, 311), (remaining, 755, 311),
                ("REWARD", 312, 336), ("PARTICIPATION FEE (FM)", 312, 420), (fee, 595, 420),
                ("NO. OF REMAINING PLAYS", 312, 450), ("No Limit", 595, 450),
                (f"Difficulty\nEasy\n\nClear Reward\n{reward}\n\nNote: First completion only.", 260, 564),
                ("Clear Conditions: Win the battle!", 260, 734)]
        out += [sf.TextItem(text, x, y, WHITE, 5, chain=(100 + n, 200 + n, 80, 91, 99))
                for n, (text, x, y) in enumerate(rows)]
    return out


check("an Extra Battle's panel reads in full for the read key, a picture's label left out",
      sf.extra_battle_details(extra_battle()) == [
          "[Quick & Immovable] Get the Crossover Costume! [2]", "START: Sep 7, 2026, 10:00:00 PM",
          "DEADLINE: Sep 14, 2026, 9:00:00 PM (19:55 remaining)", "PARTICIPATION FEE (FM): 2000 FM",
          "NO. OF REMAINING PLAYS: No Limit", "Difficulty: Easy", "Clear Reward: \"Forest\" Gem, 100 EXP",
          "Note: First completion only.", "Clear Conditions: Win the battle!"],
      repr(sf.extra_battle_details(extra_battle())))
arrival = narrate([(0.0, [extra_battle()[0]]), (0.5, extra_battle()), (1.0, extra_battle()), (2.0, extra_battle())])
check("arriving at BEGIN BATTLE says the event's title, deadline, fee, difficulty and clear conditions once",
      [s for _, s in arrival] == ["Extra Battle",
                                  "[Quick & Immovable] Get the Crossover Costume! [2]. "
                                  "DEADLINE: Sep 14, 2026, 9:00:00 PM (19:55 remaining). "
                                  "PARTICIPATION FEE (FM): 2000 FM. Difficulty: Easy. "
                                  "Clear Conditions: Win the battle! BEGIN BATTLE"], repr(arrival))
check("no Extra Battle details elsewhere", sf.extra_battle_details(on_story) == []
      and sf.extra_battle_details(extra_battle(panel=False)) == [])

# The bumpers swap the panel for another event's while BEGIN BATTLE stays gold.
next_event = extra_battle(title="Middle Class Shadaloo Grunt!", fee="500 FM")
counted_down = extra_battle(remaining="(19:54 remaining)")
between = narrate([(0.0, [extra_battle()[0]]), (0.5, extra_battle()), (1.0, counted_down),
                   (2.0, counted_down), (3.0, next_event), (4.0, next_event), (5.0, extra_battle())])
same_title = extra_battle(reward="RASHID : Airman")
sharing = narrate([(0.0, [extra_battle()[0]]), (0.5, extra_battle()), (1.0, extra_battle()),
                   (2.0, same_title), (3.0, same_title)])
check("two events sharing a title are still both named, their rewards differing",
      [s for _, s in sharing][-1:] == ["[Quick & Immovable] Get the Crossover Costume! [2]"], repr(sharing))
check("moving between events names each one, and a deadline ticking down says nothing",
      [s for _, s in between] == ["Extra Battle",
                                  "[Quick & Immovable] Get the Crossover Costume! [2]. "
                                  "DEADLINE: Sep 14, 2026, 9:00:00 PM (19:55 remaining). "
                                  "PARTICIPATION FEE (FM): 2000 FM. Difficulty: Easy. "
                                  "Clear Conditions: Win the battle! BEGIN BATTLE",
                                  "Middle Class Shadaloo Grunt!",
                                  "[Quick & Immovable] Get the Crossover Costume! [2]"], repr(between))

MISSIONS_TEXT = (" Perform a cross-up 10 time(s)!\nDEADLINE:Sep 15, 2026, 9:00:00 PM (Days left: 1) Reward: 50 Fight Money\n\n"
                 " Win 1 Battle Lounge match(es)!\nDEADLINE:Sep 17, 2026, 9:00:00 PM (Days left: 3) Reward: 500 Fight Money\n\n")
EXTRA_BATTLES_TEXT = ("[Quick & Immovable] Get the Crossover Costume! [2]\n     Costume: RASHID : Airman\n"
                      "    DEADLINE:Sep 14, 2026, 9:00:00 PM ( 4:50 remaining)\n    Reward:  \"Forest\" Gem,  100 EXP\n\n"
                      "Get Your Hands on Fortune Tickets!\n    DEADLINE:Sep 14, 2026, 9:00:00 PM ( 0:05 remaining)\n"
                      "    Reward:  Fortune Tickets,  100 EXP\n\n"
                      "[Quick & Immovable] Get the Crossover Costume! [2]\n     Costume: BALROG : Gutsman\n"
                      "    DEADLINE:Sep 14, 2026, 9:00:00 PM ( 1:00 remaining)\n    Reward:  \"Forest\" Gem,  100 EXP\n\n")


def notice(kind="missions"):
    """A notice over the main menu as read live: its title, list and Close under
    one panel in their own movie, the banner behind marked. None for no notice."""
    out = [sf.TextItem("UPGRADE KIT AVAILABLE NOW", 799, 452, WHITE, 7, chain=(1, 2, 3, 4, 5, 6, 7), chosen=True),
           sf.TextItem("Go to the purchase screen for content displayed in the Information section.", 110, 992,
                       WHITE, 5, chain=(8, 9, 5, 6, 7))]
    if kind is not None:
        title, text = {"missions": ("Current Missions", MISSIONS_TEXT),
                       "extra": ("Currently Available Extra Battle (not completed)", EXTRA_BATTLES_TEXT)}[kind]
        out += [sf.TextItem(text, 520, 440, (0.62, 0.62, 0.62, 0.5), 6, chain=(20, 21, 22, 23, 24, 25)),
                sf.TextItem(title, 1483, 440, WHITE, 8, chain=(40, 41, 42, 21, 22, 23, 24, 25)),
                sf.TextItem("Close", 960, 690, WHITE, 7, chain=(30, 31, 32, 22, 23, 24, 25))]
    sf.mark_notice(out)
    return out


check("a notice's Close is selected and the banner behind it is not",
      [it.text for it in notice() if it.selected] == ["Close"], repr([it.text for it in notice() if it.selected]))
check("the banner stays marked once the notice has gone",
      [it.text for it in notice(None) if it.selected] == ["UPGRADE KIT AVAILABLE NOW"])
check("missions read in full for the read key, counts and dates in words",
      sf.notice_details(notice()) == [
          "Current Missions", "Perform a cross-up 10 times!", "1 day left, deadline September 15, 2026, 9:00 PM",
          "Reward 50 Fight Money", "Win 1 Battle Lounge match!", "3 days left, deadline September 17, 2026, 9:00 PM",
          "Reward 500 Fight Money"], repr(sf.notice_details(notice())))
check("Extra Battles read in full, detail lines kept and time remaining in words",
      sf.notice_details(notice("extra")) == [
          "Currently Available Extra Battle (not completed)", "[Quick & Immovable] Get the Crossover Costume! [2]",
          "Costume: RASHID : Airman", "4 hours 50 minutes remaining, deadline September 14, 2026, 9:00 PM",
          "Reward \"Forest\" Gem, 100 EXP", "Get Your Hands on Fortune Tickets!",
          "5 minutes remaining, deadline September 14, 2026, 9:00 PM", "Reward Fortune Tickets, 100 EXP",
          "[Quick & Immovable] Get the Crossover Costume! [2]", "Costume: BALROG : Gutsman",
          "1 hour remaining, deadline September 14, 2026, 9:00 PM", "Reward \"Forest\" Gem, 100 EXP"],
      repr(sf.notice_details(notice("extra"))))
opening = narrate([(0.0, notice(None)), (0.5, notice()), (1.0, notice()), (1.5, notice(None))])
check("a notice says its list once as Close is reached, and closing says where the cursor is",
      [s for _, s in opening] == ["UPGRADE KIT AVAILABLE NOW",
                                  "Current Missions. Perform a cross-up 10 times! Win 1 Battle Lounge match! "
                                  "Press Alt R for more information. Close",
                                  "UPGRADE KIT AVAILABLE NOW"],
      repr(opening))
following = narrate([(0.0, notice()), (0.5, notice("extra")), (1.0, notice("extra"))])
check("the next notice is introduced though Close stays where it was, a battle named once with whose costumes",
      [s for _, s in following] == [
          "Current Missions. Perform a cross-up 10 times! Win 1 Battle Lounge match! Press Alt R for more information. Close",
          "Currently Available Extra Battle (not completed). [Quick & Immovable] Get the Crossover Costume! [2]. "
          "For RASHID and BALROG. Get Your Hands on Fortune Tickets! Press Alt R for more information. Close"],
      repr(following))
check("no notice lists elsewhere", sf.notice_details(on_story) == [] and sf.notice_details(extra_battle()) == [])

nmem = FakeMemory()
nroot = display_object(nmem, 0, 0, 0, WHITE)
npanel = display_object(nmem, nroot, 0, 0, WHITE)
nholder = display_object(nmem, npanel, 0, 0, WHITE)
text_field(nmem, nholder, 520, 440, MISSIONS_TEXT.split("\n"), tint=(0.62, 0.62, 0.62, 0.5))
text_field(nmem, display_object(nmem, nholder, 0, 0, WHITE), 1483, 440, ["Current Missions"], tint=(1, 1, 1, 0))
faded = display_object(nmem, nholder, 0, 0, (1, 1, 1, 0))
text_field(nmem, faded, 300, 300, ["Faded away"], tint=(1, 1, 1, 0))
text_field(nmem, display_object(nmem, display_object(nmem, npanel, 0, 0, WHITE), 0, 0, WHITE), 960, 690, ["Close"])
nread = sf.ScaleformText(nmem, MODULE).items()
check("a notice's title, transparent in its own field alone, is read, and Close is selected",
      [it.text.strip() for it in nread] == [MISSIONS_TEXT.strip(), "Current Missions", "Close"]
      and [it.text for it in nread if it.selected] == ["Close"], repr([(it.text[:20], it.selected) for it in nread]))

imem = FakeMemory()
iroot = display_object(imem, 0, 0, 0, WHITE)
picture_field(imem, display_object(imem, iroot, 520, 440, WHITE), 0, 0,
              [("text", "DEADLINE:Sep 15, 2026, 9:00:00 PM (Days left: 1) Reward: "), ("picture", "icon_FM"),
               ("text", "50")])
ireader = sf.ScaleformText(imem, MODULE)
picture_field(imem, display_object(imem, iroot, 520, 600, WHITE), 0, 0,
              [("picture", "USA"), ("text", "Kongster")])
sf._country_names = {"USA": "United States"}
reward = [it.text for it in ireader.items()]
sf._country_names = None
check("a flag before a Fighter ID is said as its country",
      "United States, Kongster" in reward, repr(reward))
reward = [text for text in reward if "Kongster" not in text]
check("a Fight Money picture is said after its amount",
      reward == ["DEADLINE:Sep 15, 2026, 9:00:00 PM (Days left: 1) Reward: 50 Fight Money"] and not ireader.unknown_pictures,
      repr(reward))

logging_in = [item("Logging into the server...", 960, 886)]
sf._country_names = {"AFG": "Afghanistan", "AGO": "Angola", "ALB": "Albania", "BHS": "Bahamas, The"}
fmem = FakeMemory()
froot = display_object(fmem, 0, 0, 0, WHITE)
fgrid = display_object(fmem, froot, 360, 260, WHITE)
ftiles, fparts = [], {}
for n, code in enumerate(("OTH", "AFG", "AGO", "ALB")):
    tile = display_object(fmem, fgrid, 152 * n, 0, WHITE)
    script, node, chars = fmem.alloc(0x100), fmem.alloc(0x20), fmem.alloc(8)
    fmem.put(tile + sf.TILE_SCRIPT_OBJECT, "<Q", script)
    fmem.put(script + sf.SCRIPT_COUNTRY_STRING, "<Q", node)
    fmem.put(node, "<Q", chars)
    fmem.buf[chars - HEAP:chars - HEAP + 4] = code.encode("ascii") + b"\0"
    outline_flags = 1 | sf.NODE_VISIBLE if n == 2 else 1 & ~sf.NODE_VISIBLE
    fparts[tile] = [display_object(fmem, tile, 0, 0, WHITE if n == 2 else (0.4, 0.4, 0.4, 1)),
                    display_object(fmem, tile, 0, 0, WHITE, flags=outline_flags)]
    ftiles.append(tile)
check("a Home screen tile gives its country code, the game's logo included",
      [sf.tile_country(fmem.ptr, fmem.read, t) for t in ftiles] == ["OTH", "AFG", "AGO", "ALB"])
check("a tile without a country gives none", sf.tile_country(fmem.ptr, fmem.read, fgrid) is None)
check("country names are said naturally",
      [sf.country_name(c) for c in ("OTH", "AGO", "BHS", "XYZ")] == ["Other", "Angola", "The Bahamas", "XYZ"])
freader = sf.ScaleformText(fmem, MODULE)
ftree = {fgrid: ftiles, froot: [fgrid], **fparts}
freader.children = lambda obj: ftree.get(obj, [])
freader._grids = {fgrid: ftiles}
flag_screen = [sf.TextItem("All", 755, 192, WHITE, 3, chain=(fmem.alloc(8), froot + 1, froot)),
               sf.TextItem("Please select your Home.", 110, 992, WHITE, 3, chain=(fmem.alloc(8), froot + 2, froot))]
freader.mark_choices(flag_screen)
check("the Home screen's selected flag is said as its country, with the tab above it",
      [it.text for it in flag_screen if it.selected] == ["All", "Angola"]
      and all(it.shown for it in flag_screen), repr([(it.text, it.selected) for it in flag_screen]))


def home(tab, country, tile):
    return [sf.TextItem(tab, 755, 192, WHITE, 3, chain=(1, 2, 3), chosen=True),
            sf.TextItem(country, 360 + 152 * tile, 260, WHITE, 3, chain=(10 + tile, 9, 3), chosen=True,
                        slot=hash((10 + tile, tab)) & 0x7FFFFFFFFFFFFFFF),
            sf.TextItem("Please select your Home.", 110, 992, WHITE, 3, chain=(4, 5, 3))]


switching = narrate([(0.0, home("All", "Other", 0)), (0.5, home("All", "Afghanistan", 1)),
                     (1.0, home("Asia", "Afghanistan", 1)), (1.5, home("Asia", "Bahrain", 2))])
check("moving says the country, and switching tabs says the tab first",
      [s for _, s in switching] == ["All. Other", "Afghanistan", "Asia. Afghanistan", "Bahrain"], repr(switching))

# The North America tab as read live: Canada and the United States among empty
# places of one part, the cursor's tile with its outline shown.
sf._country_names.update({"CAN": "Canada", "USA": "United States"})
nmem2 = FakeMemory()
nroot2 = display_object(nmem2, 0, 0, 0, WHITE)
ngrid2 = display_object(nmem2, nroot2, 360, 260, WHITE)
ntree = {nroot2: [ngrid2], ngrid2: []}
for n, code in enumerate(("CAN", "USA", None, None, None)):
    tile = display_object(nmem2, ngrid2, 152 * n, 0, WHITE)
    ntree[ngrid2].append(tile)
    if code is None:
        ntree[tile] = [display_object(nmem2, tile, 0, 0, WHITE, flags=1 & ~sf.NODE_VISIBLE)]
        continue
    script, node, chars = nmem2.alloc(0x100), nmem2.alloc(0x20), nmem2.alloc(8)
    nmem2.put(tile + sf.TILE_SCRIPT_OBJECT, "<Q", script)
    nmem2.put(script + sf.SCRIPT_COUNTRY_STRING, "<Q", node)
    nmem2.put(node, "<Q", chars)
    nmem2.buf[chars - HEAP:chars - HEAP + 4] = code.encode("ascii") + b"\0"
    outline = 1 | sf.NODE_VISIBLE if code == "USA" else 1 & ~sf.NODE_VISIBLE
    ntree[tile] = [display_object(nmem2, tile, 0, 0, WHITE),
                   display_object(nmem2, tile, 0, 0, WHITE, flags=outline),
                   display_object(nmem2, tile, 0, 0, WHITE)]
nreader = sf.ScaleformText(nmem2, MODULE)
nreader.children = lambda obj: ntree.get(obj, [])
north = [sf.TextItem("North America", 755, 192, WHITE, 3, chain=(nmem2.alloc(8), nroot2 + 1, nroot2)),
         sf.TextItem("Please select your Home.", 110, 992, WHITE, 3, chain=(nmem2.alloc(8), nroot2 + 2, nroot2))]
nreader.on_home_screen = True
nreader._grids = sf.find_grids(nreader.children, {nroot2}, tiles_of=nreader._tiles_of)
nreader.mark_choices(north)
check("a tab of two flags among empty places is still read, on the Home screen",
      [it.text for it in north if it.selected] == ["North America", "United States"],
      repr([(it.text, it.selected) for it in north]))
nreader.on_home_screen = False
check("and nowhere else", sf.find_grids(nreader.children, {nroot2}, tiles_of=nreader._tiles_of) == {})
sf._country_names = None
ID_ERROR = '"Kong" doesn\'t meet the minimum character requirement.'


def id_error(chosen):
    """The Fighter ID error as logged: the message, and Next drawn either as a
    chosen button in its layer or plain, flickering between the two."""
    message = sf.TextItem(ID_ERROR, 520, 440, (0.62, 0.62, 0.62, 0.5), 3, chain=(1, 90, 99))
    if chosen:
        return [message, sf.TextItem("Next", 1161, 671, (1, 1, 1, 0.15), 5, chain=(2, 3, 80, 90, 99),
                                     chosen=True, group=80)]
    return [message, sf.TextItem("Next", 960, 690, WHITE, 4, chain=(4, 5, 90, 99))]


flicker = narrate([(0.0, id_error(True)), (3.0, id_error(False)), (3.3, id_error(True)), (4.0, id_error(False)),
                   (4.3, id_error(True))])
check("a prompt's only button flickering does not cut off its message",
      [s for _, s in flicker] == [f"{ID_ERROR} Next"], repr(flicker))
check("moving between two buttons still names each",
      [s for _, s in narrate([(0.0, on_no), (0.5, on_yes), (1.0, on_no)])][-2:] == ["Yes", "No"])
ENTRY_FOOT = "Please enter text using the keyboard.  /ESCAPE Key: Cancel entry and close window  "


def fighter_id_entry(typed):
    """The Fighter ID entry as read live: the prompt and, once something is typed,
    the field under it, both three levels under one panel, and the keyboard line."""
    out = [sf.TextItem("Please enter your Fighter ID.", 598, 409, WHITE, 5, chain=(1, 2, 3, 50, 60)),
           sf.TextItem(ENTRY_FOOT, 110, 992, WHITE, 3, chain=(7, 8, 70))]
    if typed:
        out.append(sf.TextItem(typed, 598, 482, GREY, 5, chain=(4, 5, 6, 50, 60)))
    return out


check("the Fighter ID entry gives its prompt and what is typed",
      sf.text_entry(fighter_id_entry("Kon")) == ("Please enter your Fighter ID.", "Kon")
      and sf.text_entry(fighter_id_entry("")) == ("Please enter your Fighter ID.", ""))
check("no text entry without the keyboard line", sf.text_entry(fighter_id_entry("Kon")[:1] + [
    sf.TextItem("Kon", 598, 482, GREY, 5, chain=(4, 5, 6, 50, 60))]) is None and sf.text_entry(on_story) is None)
check("the read key spells what is typed and counts it",
      sf.entry_value_words("Kon_9") == "Kon_9, 5 characters: capital K, o, n, underscore, 9"
      and sf.entry_value_words("") == "Empty")
typing = narrate([(0.0, [item("Next", 1161, 671)]), (0.5, fighter_id_entry("")), (0.8, fighter_id_entry("")),
                  (1.0, fighter_id_entry("K")), (1.2, fighter_id_entry("Ko")), (1.4, fighter_id_entry("Koo")),
                  (1.6, fighter_id_entry("Ko")), (1.8, fighter_id_entry("")), (2.0, fighter_id_entry(""))])
check("arriving says the prompt and how to type, then each character typed or deleted",
      [s for _, s in typing] == ["Please enter your Fighter ID. Please enter text using the keyboard. "
                                 "Escape key: Cancel entry and close window",
                                 "capital K", "o", "o", "o deleted", "capital K, o deleted"], repr(typing))
def training(values, own, other):
    """Training's attack data as logged: labels, player 1's values on the left, player 1's
    frame readout on the right (`own`) and the other side's on the left (`other`)."""
    out = [item(sf.ATTACK_LABELS, 98, 195), item("Frame", 497, 196), item("Frame", 1457, 195),
           item("0(+0)\n0(+0)\n0\n0%\n-", 1152, 195), item(values, 338, 195)]
    return out + ([item(own, 1696, 195)] if own else []) + ([item(other, 621, 195)] if other else [])


TWO_HITS = "57(+27)\n133(+63)\n2\n90%\nHIGH"
data = sf.attack_data(training(TWO_HITS, "0 (+9)", None))
check("Training's attack data is read for player 1",
      data is not None and (data.damage, data.combo, data.scaling, data.level, data.counter, data.advantage,
                            data.other_counter) == (57, 2, "90%", "HIGH", 0, 9, None), repr(data))
check("an attack's result is said shortly, a block as blocked, a knockdown with no claim of one",
      [sf.attack_summary(sf.attack_data(training(v, f, None))) for v, f in (
          (TWO_HITS, "0 (+9)"), ("0(+0)\n0(+0)\n0\n100%\nHIGH", "0 (-2)"), ("33(+33)\n0(+0)\n0\n100%\nHIGH", "0 (+52)"),
          ("30(+30)\n70(+70)\n1\n100%\nHIGH", "0 (0)"))]
      == ["2 hits, 57 damage, plus 9", "Blocked, minus 2", "33 damage, plus 52", "1 hit, 30 damage, even"])
check("the read key gives all of it",
      mn.phrase(sf.attack_details(data)) == "Combo 2. Damage 57, last hit 27. Stun 133, last hit 63. "
      "Damage scaling 90 percent. Attack level high. Frame advantage plus 9", repr(mn.phrase(sf.attack_details(data))))
check("no attack data away from Training", sf.attack_data(on_story) is None)
ONE_HIT = "30(+30)\n70(+70)\n1\n100%\nHIGH"
combo = narrate([(0.0, training(ONE_HIT, "0 (-4)", None)),
                 (1.0, training(ONE_HIT, "16 (-4)", "12 (+4)")), (1.1, training(ONE_HIT, "6 (-4)", "2 (+4)")),
                 (1.2, training(TWO_HITS, "19 (-4)", "15 (+4)")), (1.3, training(TWO_HITS, "7 (-4)", "3 (+4)")),
                 (1.4, training(TWO_HITS, "1 (+9)", "10 (-9)")), (1.5, training(TWO_HITS, "0 (+9)", "4 (-9)")),
                 (1.6, training(TWO_HITS, "0 (+9)", "0 (-9)")), (1.7, training(TWO_HITS, "0 (+9)", None)),
                 (2.0, training(TWO_HITS, "0 (+9)", None)), (3.0, training(TWO_HITS, "0 (+9)", None)),
                 (4.0, training(TWO_HITS, "14 (+9)", None)), (4.2, training(TWO_HITS, "10 (-4)", "12 (+4)")),
                 (4.5, training(TWO_HITS, "0 (-4)", "0 (+4)")), (5.0, training(TWO_HITS, "0 (-4)", None))])
check("a combo is said once when over, not hit by hit, and the same attack again is said again",
      [s for _, s in combo] == ["2 hits, 57 damage, plus 9", "2 hits, 57 damage, minus 4"], repr(combo))


def narrate_meter(readings):
    """As `narrate`, with Polarity's frame meter for player 1 at each reading."""
    shown = {}
    narrator = mn.Narrator(meter=lambda: shown.get("now"))
    out = []
    for now, items, meter in readings:
        shown["now"] = meter
        said = narrator.step(items, now)
        if said:
            out.append((now, said))
    return out


# A whiff moves Training's attack data not at all; Polarity's meter fills in
# its startup and total, then empties as the next move starts. A hit moves
# the attack data first, and the meter's figures join its line.
still = training(ONE_HIT, "0 (0)", None)
WHIFFED = {"Startup": 4, "Total": 13, "Active": 2, "Recovery": 8}
moves = narrate_meter([(0.0, still, {}), (0.2, still, {"Startup": 4}), (0.4, still, WHIFFED),
                       (0.6, still, WHIFFED), (0.8, still, WHIFFED),
                       (1.0, still, {}), (1.2, training(TWO_HITS, "12 (+5)", "16 (-5)"), {"Startup": 4}),
                       (1.4, training(TWO_HITS, "0 (+5)", "4 (-5)"), {"Startup": 4, "Total": 13}),
                       (1.6, training(TWO_HITS, "0 (+5)", None), {"Startup": 4, "Total": 13, "Advantage": 5}),
                       (1.9, training(TWO_HITS, "0 (+5)", None), {"Startup": 4, "Total": 13, "Advantage": 5}),
                       (2.2, training(TWO_HITS, "0 (+5)", None), {"Startup": 4, "Total": 13, "Advantage": 5})])
check("with Polarity's frame meter, a whiff says startup, active and recovery, a hit adds the startup to its line",
      [s for _, s in moves] == ["Startup 4, active 2, recovery 8", "2 hits, 57 damage, plus 5, startup 4"], repr(moves))
check("without Polarity, a hit's line is as before",
      [s for _, s in narrate([(t, items) for t, items, _ in [(0.0, still, None), (1.2, training(TWO_HITS, "12 (+5)", "16 (-5)"), None),
                                                             (1.6, training(TWO_HITS, "0 (+5)", None), None),
                                                             (2.2, training(TWO_HITS, "0 (+5)", None), None)]])]
      == ["2 hits, 57 damage, plus 5"])


def hits(n):
    return f"{24 * n + 30}(+24)\n{40 * n}(+40)\n{n}\n80%\nHIGH"


# As logged at 20:38:48: through a long combo both frame texts go away, and
# the hits land about a third of a second apart.
hidden = [(0.0, training(ONE_HIT, "0 (-4)", None))]
hidden += [(0.1 + 0.33 * k, training(hits(k + 2), None, None)) for k in range(7)]
ending = [(2.5, training(hits(8), None, "27 (0)")), (3.0, training(hits(8), "14 (-10)", "4 (+10)")),
          (3.2, training(hits(8), "0 (-10)", "0 (+10)")), (3.4, training(hits(8), "0 (-10)", "0 (+10)")),
          (3.6, training(hits(8), "0 (-10)", "0 (+10)")), (4.0, training(hits(8), "0 (-10)", None))]
long_combo = narrate(hidden + ending)
check("a combo whose frame counters are hidden between hits is said once, at its end, with its advantage",
      [s for _, s in long_combo] == ["8 hits, 222 damage, minus 10"], repr(long_combo))
never = narrate(hidden + [(2.5 + 0.5 * k, training(hits(8), None, None)) for k in range(6)])
check("and if the counters never come back, once the numbers have held still",
      [s for _, s in never] == ["8 hits, 222 damage"], repr(never))

# Recording the dummy, as logged recording wake-up actions on 2026-11-13: a
# frame of "Ready? 0.0", the countdown by tenths from 2.9, then the time
# recorded in the same place, then nothing there once recording is over.
def record_screen(text):
    return training(ONE_HIT, "0 (0)", None) + ([item(text, 802, 188)] if text else [])


def narrate_cues(readings):
    """As `narrate`, with the sounds asked for among what is said: ("tick"), ("go")."""
    heard = []
    narrator = mn.Narrator(cue=lambda name: heard.append(f"({name})"))
    out = []
    for now, items in readings:
        said = narrator.step(items, now)
        out += [(now, h) for h in heard] + ([(now, said)] if said else [])
        heard.clear()
    return out


# The countdown ends as its text goes; the time recorded shows from the first input.
countdown = [(0.0, record_screen("Ready? 0.0"))]
countdown += [(0.1 * (30 - k), record_screen(f"Ready? {k / 10:.1f}")) for k in range(29, -1, -1)]
recorded = [(3.1 + 0.1 * k, record_screen(f"{0.1 * k:.1f}")) for k in range(20)]
over = [(5.1, record_screen(None)), (5.3, record_screen(None)), (5.5, record_screen(None))]
recording = narrate_cues(countdown + [(3.05, record_screen(None))] + recorded + over)
check("recording's countdown ticks as each second starts, sounds its end as it goes, and says when it stops",
      recording == [(0.1, "(tick)"), (1.1, "(tick)"), (2.1, "(tick)"), (3.05, "(go)"), (5.5, "Recording stopped")],
      repr(recording))
check("a shorter wait counts down from where it starts",
      narrate_cues([(0.0, record_screen("Ready? 0.0")), (0.1, record_screen("Ready? 0.9")),
                    (0.6, record_screen("Ready? 0.4")), (1.0, record_screen("Ready? 0.0")),
                    (1.05, record_screen("0.1")), (1.1, record_screen("0.2"))])
      == [(0.1, "(tick)"), (1.05, "(go)")])
# As the user's tries logged on 2026-11-27 (14:11:36 and six more): pressing
# nothing while the dummy got up, the time recorded showed 0.0 about a second
# after the countdown, and the game went back to the menu.
late = [(0.0, record_screen("Ready? 1.0")), (0.5, record_screen("Ready? 0.4")), (0.9, record_screen("Ready? 0.1")),
        (1.0, record_screen(None)), (1.5, record_screen(None)), (2.0, record_screen(None)),
        (2.1, record_screen("0.0")), (2.6, record_screen("0.0")), (3.1, record_screen("0.0"))] + [
        (3.2 + t, items) for t, items in over]
check("the end sounds as the countdown goes, not when the time recorded shows; at 0.0 nothing was recorded",
      narrate_cues(late) == [(0.0, "(tick)"), (1.0, "(go)"), (8.3, "Nothing recorded")], repr(narrate_cues(late)))
def record_attack(text, values, own):
    return training(values, own, None) + ([item(text, 802, 188)] if text else [])


blocked = narrate_cues([(0.0, record_attack("Ready? 0.9", ONE_HIT, "0 (0)")), (0.7, record_attack("Ready? 0.2", ONE_HIT, "0 (0)")),
                        (1.0, record_attack(None, ONE_HIT, "0 (0)")),
                        (1.2, record_attack("0.0", "0(+0)\n0(+0)\n0\n100%\nHIGH", "0 (0)")),
                        (1.8, record_attack("0.0", "0(+0)\n0(+0)\n0\n100%\nHIGH", "0 (0)")),
                        (2.5, record_attack(None, "0(+0)\n0(+0)\n0\n100%\nHIGH", "0 (0)")),
                        (3.0, record_attack(None, "0(+0)\n0(+0)\n0\n100%\nHIGH", "0 (0)"))])
check("the attack data stirring while recording the dummy says nothing of it",
      blocked == [(0.0, "(tick)"), (1.0, "(go)"), (2.5, "Nothing recorded")], repr(blocked))
paused = [(0.0, record_screen("Ready? 2.9")), (0.5, record_screen("Ready? 2.4")), (0.6, record_screen(None)),
          (2.0, record_screen(None)), (3.0, record_screen(None)), (4.0, record_screen(None))]
check("a countdown covered partway through is not its end",
      narrate_cues(paused) == [(0.0, "(tick)")], repr(narrate_cues(paused)))
check("a recording played back shows its time with no countdown, and sounds nothing",
      narrate_cues([(0.1 * k, record_screen(f"{0.1 * k:.1f}")) for k in range(10)] + over) == [])
# Button names come from the player's saved choice; the tests choose their own.
buttons._settings = {"button_names": "xbox"}
CONTROLLER_LABELS = list(sf.CONTROLLER_ROWS)
SAVED_LAYOUT = bytes([4, 5, 6, 7, 8, 9, 10, 11, 17, 17, 17, 17, 17, 17, 17, 0])
EDITED_LAYOUT = bytes([4, 5, 6, 7, 17, 9, 10, 11, 8, 17, 17, 17, 17, 17, 17, 3])


def controller(at, layout):
    """Training's Controller Setting as read live: the heading, fourteen action rows, one gold."""
    out = [item("Controller Type", 739, 156, GREY), item("CUSTOM", 1051, 160, GREY)]
    out += [item(label, 804, 199 + 44 * n, GOLD if label == at else GREY) for n, label in enumerate(CONTROLLER_LABELS)]
    sf.mark_controller_buttons(out, layout)
    return out


check("each Controller Setting row gets its button from the layout being edited",
      [(it.text, it.note) for it in controller("Throw", EDITED_LAYOUT) if it.note][6:8] +
      [(it.text, it.note) for it in controller("Throw", EDITED_LAYOUT) if it.note][12:14]
      == [("Throw", "left bumper"), ("V-Skill", "none"), ("Button Combo 3", "none"), ("Button Combo 4", "left trigger")])
check("the saved layout gives the game's defaults, three punches on Button Combo 3",
      {it.text: it.note for it in controller("Throw", SAVED_LAYOUT)}["Button Combo 3"] == "left bumper"
      and {it.text: it.note for it in controller("Throw", SAVED_LAYOUT)}["Hard Punch"] == "right bumper")
check("no buttons from a layout that makes no sense",
      not any(it.note for it in controller("Throw", bytes([40] * 16))) and sf.on_controller_setting(controller("Throw", None)))
editing = narrate([(0.0, controller("Hard Kick", SAVED_LAYOUT)), (0.5, controller("Throw", SAVED_LAYOUT)),
                   (1.0, controller("Throw", EDITED_LAYOUT)), (1.5, controller("V-Skill", EDITED_LAYOUT))])
check("moving says each action's button, and assigning one says it and where it came from",
      [s for _, s in editing] == ["Hard Kick. right trigger. Press Alt B to cycle through button styles.", "Throw. none",
                                  "left bumper, moved from Button Combo 3",
                                  "V-Skill. none"], repr(editing))
scratch_ini = Path(tempfile.gettempdir()) / "sfv-access-test-Input2.ini"
scratch_ini.write_text("[AssignButton]\n0_CurrentInterface=0\n\n[AssignKeyboard]\n" + "".join(
    f"KeyboardKeys_{i}={k}\n" for i, k in enumerate(
        "W S D A B N G H K J Comma M Period Slash Enter Escape".split())) + "\n[AssignController]\n0_Interface=0\n",
    encoding="utf-8")
assert scratch_ini.parent != ROOT
buttons.INPUT_INI = scratch_ini
default_pad = {"LP": 4, "MP": 5, "HP": 9, "LK": 6, "MK": 7, "HK": 11, "3P": 8, "3K": 10, "none": 17}
check("keyboard names follow the game's saved bindings, the punches on G H J and kicks on B N M",
      {k: buttons.name(v, "keyboard") for k, v in default_pad.items()}
      == {"LP": "G", "MP": "H", "HP": "J", "LK": "B", "MK": "N", "HK": "M", "3P": "K", "3K": "Comma", "none": "none"},
      repr({k: buttons.name(v, "keyboard") for k, v in default_pad.items()}))
check("PlayStation names",
      [buttons.name(n, "playstation") for n in (4, 5, 6, 7, 8, 11)] == ["square", "triangle", "cross", "circle", "L1", "R2"])
check("key names are said as words", buttons.key_words("LeftShift") == "Left Shift" and buttons.key_words("F1") == "F1")
check("Alt B cycles the styles and remembers the choice",
      [buttons.next_style(), buttons.next_style(), buttons.next_style()] == ["playstation", "keyboard", "xbox"]
      and json.loads(buttons.SETTINGS.read_text(encoding="utf-8"))["button_names"] == "xbox")
buttons._settings = {"button_names": "keyboard"}
check("the Controller Setting rows say keys when keyboard is chosen",
      {it.text: it.note for it in controller("Throw", EDITED_LAYOUT)}["Throw"] == "K")
buttons._settings = {"button_names": "xbox"}
def preview(layout):
    """Button Preview over Controller Setting: the rows behind, none gold, and the close hint."""
    out = [item("Controller Type", 739, 156, GREY), item("CUSTOM", 1051, 160, GREY)]
    out += [item(label, 804, 199 + 44 * n, GREY) for n, label in enumerate(CONTROLLER_LABELS)]
    out.append(item("  Hold to close", 642, 867))
    sf.mark_controller_buttons(out, layout)
    return out


PREVIEW_SAID = ("Button Preview. X, light punch. Y, medium punch. right bumper, heavy punch. left bumper, throw. "
                "A, light kick. B, medium kick. right trigger, heavy kick. left trigger, all three kicks. Hold B to close.")
check("Alt R on Button Preview says the layout, button by button in the pad's order",
      sf.preview_summary(preview(EDITED_LAYOUT)) == PREVIEW_SAID and sf.screen_summary(preview(EDITED_LAYOUT)) == (False, None),
      repr(sf.preview_summary(preview(EDITED_LAYOUT))))
buttons._settings = {"button_names": "keyboard"}
check("in keyboard keys, closing with Escape",
      sf.preview_summary(preview(SAVED_LAYOUT)).startswith("Button Preview. G, light punch. H, medium punch. J, heavy punch. K, all three punches.")
      and sf.preview_summary(preview(SAVED_LAYOUT)).endswith("Hold Escape to close."), repr(sf.preview_summary(preview(SAVED_LAYOUT))))
buttons._settings = {"button_names": "xbox"}
opened = narrate([(0.0, controller("Throw", EDITED_LAYOUT)), (0.5, preview(EDITED_LAYOUT)),
                  (1.0, preview(EDITED_LAYOUT)), (2.0, preview(EDITED_LAYOUT))])
check("opening Button Preview says how to use it once, not the whole layout",
      [s for _, s in opened] == [f"Throw. left bumper. {mn.CONTROLS_HINT}",
                                 "Button Preview. Press a button to hear what it does. Hold B to close."], repr(opened))
check("a press says what the button does in the layout being edited",
      [sf.press_words(n, EDITED_LAYOUT) for n in (4, 8, 10, 14, 0)]
      == ["light punch", "throw", "all three kicks", "Start, no action", "up"],
      repr([sf.press_words(n, EDITED_LAYOUT) for n in (4, 8, 10, 14, 0)]))

KEY_COLUMN = ["W", "S", "D", "A", "B", "N", "G", "H", "J", "K", "M", ",", "/", ".", "Enter", "Escape"]


def keyboard_settings(keys=KEY_COLUMN):
    out = [item("Keyboard Settings", 646, 45), item("Other Settings", 157, 331, GOLD)]
    out += [item(k, 796, 109 + 42 * n, (0.27, 0.27, 0.27, 0.5)) for n, k in enumerate(keys)]
    out += [item("Redo keyboard mapping", 646, 814, GOLD), item("Close", 646, 856, GREY)]
    return out


check("Keyboard Settings lists each key with what it does in the saved layout",
      mn.phrase(sf.keyboard_details(keyboard_settings(), SAVED_LAYOUT))
      == "Keyboard Settings. W, up. S, down. D, right. A, left. B, light kick. N, medium kick. G, light punch. "
         "H, medium punch. J, heavy punch. K, all three punches. M, heavy kick. comma, all three kicks. "
         "slash, right stick press. period, left stick press. Enter, Start. Escape, Back",
      repr(mn.phrase(sf.keyboard_details(keyboard_settings(), SAVED_LAYOUT))))
check("without the layout, the keys are said with their buttons",
      sf.keyboard_details(keyboard_settings(), None)[5] == "B, the A button")
check("no key list without the whole column", sf.keyboard_rows(keyboard_settings(KEY_COLUMN[:10])) == []
      and sf.keyboard_rows(on_story) == [])
kb_visit = narrate([(0.0, [item("Other Settings", 157, 331, GOLD)]), (0.5, keyboard_settings()), (1.0, keyboard_settings())])
check("arriving at Keyboard Settings points to Alt R once",
      [s for _, s in kb_visit][-1].endswith("Redo keyboard mapping. Press Alt R to hear which key does what.")
      and len(kb_visit) == 2, repr(kb_visit))

def mapping_step(done, prompt):
    """Redo keyboard mapping as read live: the first `done` keys set, the next row lit
    with "-", and the instruction in the description line."""
    keys = KEY_COLUMN[:done] + ["-"] * (len(KEY_COLUMN) - done)
    out = [item("Keyboard Settings", 646, 45)]
    out += [item(k, 796, 109 + 42 * n, GOLD if n == done else (0.27, 0.27, 0.27, 0.5)) for n, k in enumerate(keys)]
    out += [item("Redo keyboard mapping", 646, 814, (0.6, 0.6, 0.6, 1)), item("Close", 646, 856, (0.6, 0.6, 0.6, 1)),
            item(prompt, 110, 992)]
    return out


SKIP = " (You can press Up/Down/Left/Right to skip.)"
steps = narrate([(0.0, mapping_step(0, "Press the key to be assigned to up ." + SKIP)),
                 (0.5, mapping_step(0, "Press the key to be assigned to up ." + SKIP)),
                 (1.0, mapping_step(1, "Press the key to be assigned to down ." + SKIP)),
                 (1.5, mapping_step(4, "Press the key to be assigned to the A button, light kick.")),
                 (2.0, mapping_step(5, "Press the key to be assigned to the B button, medium kick."))])
check("keyboard mapping says each step, the skip note once, and the key just assigned",
      [s for _, s in steps] == ["Press the key to be assigned to up." + SKIP,
                                "W. Press the key to be assigned to down.",
                                "S. D. A. Press the key to be assigned to the A button, light kick.",
                                "B. Press the key to be assigned to the B button, medium kick."], repr(steps))
left_step = mapping_step(2, "Press the key to be assigned to back." + SKIP)
trigger_step = mapping_step(9, "Press the key to be assigned to the right trigger button, heavy kick.")
sf.name_keyboard_step(left_step, SAVED_LAYOUT)
sf.name_keyboard_step(trigger_step, SAVED_LAYOUT)
check("keyboard mapping names each step by the row the game fills, not its swapped picture",
      [sf.keyboard_prompt(left_step), sf.keyboard_prompt(trigger_step)]
      == ["Press the key to be assigned to right." + SKIP,
          "Press the key to be assigned to the left bumper button, all three punches."],
      repr([sf.keyboard_prompt(left_step), sf.keyboard_prompt(trigger_step)]))
settings_only = keyboard_settings()
sf.name_keyboard_step(settings_only, SAVED_LAYOUT)
check("Keyboard Settings' own description is left alone",
      [it.text for it in settings_only] == [it.text for it in keyboard_settings()])

amem = FakeMemory()
aroot = display_object(amem, 0, 0, 0, WHITE)
picture_field(amem, display_object(amem, aroot, 400, 500, WHITE), 0, 0,
              [("text", "Press the key to be assigned to "), ("picture", "button_a"), ("text", ".")])
picture_field(amem, display_object(amem, aroot, 400, 600, WHITE), 0, 0,
              [("picture", "button_a"), ("text", " Fighter Profile")])
aitems = sf.ScaleformText(amem, MODULE).items()
sf.fill_pad_marks(aitems, SAVED_LAYOUT)
check("keyboard mapping's button picture is said with what the button does; hints elsewhere stay silent",
      [it.text.strip() for it in aitems] == ["Press the key to be assigned to the A button, light kick.", "Fighter Profile"],
      repr([it.text for it in aitems]))

from sfv_access import pads  # noqa: E402

state = pads._State()
state.Gamepad.wButtons = 0x4000 | 0x0100
state.Gamepad.bRightTrigger = 200
state.Gamepad.sThumbLX = -30000
check("a controller's buttons, triggers and stick are read as the game's button numbers",
      pads.pad_held(state) == {4, 8, 11, 2}, repr(pads.pad_held(state)))
check("the keyboard bindings' key names find their keys",
      [pads.virtual_key(k) for k in ("G", "Comma", "Enter", "F5", "NumPadOne", "Nonsense")]
      == [0x47, 0xBC, 0x0D, 0x74, 0x61, None])
HINT = mn.CONTROLS_HINT
arriving = narrate([(0.0, controller("Throw", None)), (1.0, controller("Throw", EDITED_LAYOUT))])
check("the layout arriving after the screen is not taken for a change",
      [s for _, s in arriving] == [f"Throw. {HINT}"], repr(arriving))
visits = narrate([(0.0, [item("Controller Setting", 410, 589, GOLD)]),
                  (0.5, controller("Light Punch", SAVED_LAYOUT)), (1.0, controller("Medium Punch", SAVED_LAYOUT)),
                  (1.5, [item("Controller Setting", 410, 589, GOLD)]), (3.0, [item("Controller Setting", 410, 589, GOLD)]),
                  (3.5, controller("Light Punch", SAVED_LAYOUT))])
check("opening Controller Setting says how to change button names, once each visit",
      [s for _, s in visits] == ["Controller Setting", f"Light Punch. X. {HINT}", "Medium Punch. Y", "Controller Setting",
                                 f"Light Punch. X. {HINT}"], repr(visits))
check("a startup status line is a screen's summary",
      sf.screen_summary(logging_in) == (True, "Logging into the server..."), repr(sf.screen_summary(logging_in)))
check("a line ending in dots among other text is not",
      sf.status_line(logging_in + [item("Dengster", 1379, 53)]) is None and sf.status_line(on_story) is None)
startup = narrate([(0.0, []), (0.05, [item(" Sub Menu", 1310, 915)]), (0.06, [item(" Sub Menu", 1310, 915)]),
                   (0.08, []), (0.1, [item("Applying Title Update Ver.07.011...", 960, 886)]), (0.3, []),
                   (1.0, logging_in), (1.2, logging_in), (1.5, logging_in), (3.0, logging_in), (4.0, [])])
shop = [item("Characters", 157, 199, GREY), item("Special", 157, 595, GOLD),
        item("Purchase content such as a Season Pass from Steam.", 110, 992)]
unavailable = shop + [item("Your selection is\ncurrently unavailable.", 95, 900)]
pressed = narrate([(0.0, shop), (0.5, unavailable), (1.0, unavailable), (2.0, unavailable), (3.0, shop),
                   (4.5, shop), (5.0, unavailable), (5.5, shop), (5.8, unavailable)])
check("the game's short message is said as it appears, once while it shows, and again when it comes back",
      [s for _, s in pressed] == ["Special", "Your selection is currently unavailable.",
                                  "Your selection is currently unavailable."], repr(pressed))
UNAVAILABLE = (0.6, 0.6, 0.6, 1.0)


def shop_stages(names, at=0, bought=()):
    """The shop's Stages list as logged: each row a name and, if bought, "Purchased",
    both in the 0.6 grey; the highlight bar's rule marks both texts on the row."""
    out = [item("Stages", 157, 331, GOLD)]
    for n, name in enumerate(names):
        y = 440 + 42 * n
        out.append(sf.TextItem(name, 491, y, UNAVAILABLE if name in bought else GREY, 7, chosen=n == at))
        if name in bought:
            out.append(sf.TextItem("Purchased", 1144, y + 4, UNAVAILABLE, 7, chosen=n == at))
    sf.mark_purchased(out)
    return out


STAGES = ["Stage: Ring of Pride", "Stage: Skies of Honor", "Stage: Ring of Justice"]
BOUGHT = STAGES[:2]
scrolling = narrate([(-0.5, [item("Stages", 157, 331, GOLD)]), (0.0, shop_stages(STAGES, 0, BOUGHT)),
                     (0.5, shop_stages(STAGES[1:], 0, BOUGHT)),
                     (1.0, shop_stages(STAGES[1:], 1, BOUGHT))])
check("a bought item says Already purchased, also when scrolling brings its label to the same place",
      [s for _, s in scrolling] == ["Stages", "Stage: Ring of Pride. Already purchased",
                                    "Stage: Skies of Honor. Already purchased",
                                    "Stage: Ring of Justice"], repr(scrolling))
check("the read key says it the same way",
      mn.selection_phrase(shop_stages(STAGES, 1, BOUGHT)) == "Stages. Stage: Skies of Honor. Already purchased",
      repr(mn.selection_phrase(shop_stages(STAGES, 1, BOUGHT))))
check("a trial's Restart Battle in the same place is left to the trial's rule",
      sf.toast([item("Restart Battle", 95, 900)]) is None
      and sf.toast([item("ZEKU: \nReceived 5000 EXP.", 95, 900)]) == "ZEKU: Received 5000 EXP.")
check("status lines are said once when they stay, not when they flash past, and the lone Sub Menu hint not at all",
      [s for _, s in startup] == ["Logging into the server..."], repr(startup))
before_fight = narrate([(0.0, [item("STAGE 2", 660, 660)]), (0.5, versus), (0.8, versus), (1.1, versus),
                        (5.0, [item("SCORE", 561, 48)])])
check("the VS screen says who is fighting once",
      [s for _, s in before_fight] == ["Opponent, ABIGAIL, V-Skill 1, V-Trigger 1. Metro City Bay Area."],
      repr(before_fight))
stage_late = narrate([(0.0, versus_screen(stage=None)), (0.1, versus_screen(stage=None)), (0.2, versus),
                      (0.4, versus), (0.7, versus), (1.0, versus)])
final_said = narrate([(0.0, arcade_result("NEXT STAGE")[:3]), (0.2, final), (0.4, final), (0.7, final), (1.0, final)])
check("the final stage says FINAL STAGE and its opponent in one sentence",
      [s for _, s in final_said] == ["FINAL STAGE. SAGAT. REWARD. 16620"], repr(final_said))
check("a stage name arriving a read late is waited for, not said in a second sentence",
      [s for _, s in stage_late] == ["Opponent, ABIGAIL, V-Skill 1, V-Trigger 1. Metro City Bay Area."],
      repr(stage_late))
check("the result screen says its summary once when complete, then the Results Menu as it moves",
      [s for _, s in said] == ["PLAYER 1 wins. Wins 1 to 0. Win streak 1 to 0. Win ratio 100 to 0 percent.",
                               "Play Again", "Return to Character/Stage Select"], repr(said))
check("phrases join without doubled punctuation",
      mn.phrase(["Are you sure?", "No", "Costume.", "Kenji"]) == "Are you sure? No. Costume. Kenji")

# Demonstrations, as logged on 2026-09-15: the tips screen while #01 loads,
# then the first page, which waits on Start Demonstration, the pause menu over
# it, and a later page's caption waiting on Proceed.
TIP_TEXT = ('With the "Character Guides" in Demonstrations, \nnot only can you get to know how to fight as your '
            'favorite character,\nbut you can also get to know  how other characters fight, \nfurther improving '
            'your odds of winning matches.')
MOVING = ("By pressing the left or right directional buttons, you can move your character towards your opponent "
          "or dodge incoming attacks.")
demo_select = [item("Demonstrations", 157, 243, GOLD), item("#01", 426, 251, GOLD), item("Basic Controls", 570, 267, GOLD),
               item("#02", 426, 331, GREY), item("Normal Attacks & Unique Attacks", 570, 347, GREY),
               item("Explains the battle system in detail using replays and descriptions.", 110, 992)]
tips_heading = sf.TextItem("DEMONSTRATION TIPS", 135, 257, WHITE, 4, chain=(601, 610, 620, 630))
tips_whole = [tips_heading, sf.TextItem("TIP 1", 420, 415, WHITE, 6, chain=(602, 640, 650, 610, 620, 630)),
              sf.TextItem(TIP_TEXT, 929, 550, WHITE, 5, chain=(603, 650, 610, 620, 630))]
ryu = sf.TextItem("RYU", 1233, 122, WHITE, 3, chain=(504, 540, 550))


def demo_page(texts, button=None, x=960):
    out = [ryu] + [sf.TextItem(text, x, y, WHITE, 4, chain=(500 + n, 510, 520, 530)) for n, (text, y) in enumerate(texts)]
    if button:
        out.append(sf.TextItem(button, 960, 960, WHITE, 5, chain=(505, 511, 512, 520, 530)))
    return out


moving = demo_page([("Moving", 344), (MOVING, 480)])
moving_waits = demo_page([("Moving", 344), (MOVING, 480)], "Start Demonstration")
pause_over = moving_waits + [sf.TextItem("PAUSE MENU", 310, 250, WHITE, 4, chain=(700, 701, 702, 703)),
                             sf.TextItem("Return to Demonstration Select", 410, 311, GOLD, 4, chain=(704, 705, 702, 703)),
                             sf.TextItem("Go to Main Menu", 410, 353, GREY, 4, chain=(706, 707, 702, 703)),
                             item("Exit the current demonstration and return to the Demonstration Select Screen.", 110, 992)]
caption = demo_page([("back and forward move your character forward and backward.\nYou can move quickly with back, "
                      "back and forward, forward, and jump with up back, up, and up forward.", 257)])
caption_waits = caption + [sf.TextItem("Proceed", 960, 960, WHITE, 5, chain=(505, 511, 512, 520, 530))]
demo_said = narrate([
    (0.0, demo_select), (0.5, demo_select),
    (1.0, [tips_heading]), (1.2, tips_whole), (1.3, []),        # a quick load: the tip shows a tenth of a second
    (2.0, [ryu, item("Beginner", 960, 491)]), (3.0, moving), (3.8, moving_waits), (4.0, moving_waits),
    (4.3, moving_waits), (5.0, moving_waits),
    (10.0, pause_over), (10.5, pause_over), (12.0, moving_waits), (12.5, moving_waits),
    (20.0, [ryu]), (20.5, caption), (21.3, caption_waits), (21.8, caption_waits), (22.5, caption_waits),
])
check("a demonstration says its tip as it loads, then each page once, when it waits for a button",
      [s for _, s in demo_said] == [
          "Demonstrations. #01. Basic Controls",
          "DEMONSTRATION TIPS. " + " ".join(TIP_TEXT.split()),
          f"Moving. {MOVING} Start Demonstration",
          "Return to Demonstration Select",
          "back and forward move your character forward and backward. You can move quickly with back, back and "
          "forward, forward, and jump with up back, up, and up forward. Proceed"], repr(demo_said))
check("the tips heading alone says nothing, waiting for its tip",
      sf.screen_summary([tips_heading]) == (True, None) and sf.demonstration_page(moving) is None)
check("the read key says the page",
      sf.screen_summary(pause_over) == (True, f"Moving. {MOVING} Start Demonstration"))

# Story's Tutorial, as logged on 2026-09-15: subtitles over its opening scene,
# English voices, then the first instruction over the fight.
def scene(speaker, line):
    return [sf.TextItem(speaker, 160, 810, WHITE, 4, chain=(801, 810, 820, 830)),
            sf.TextItem(line, 960, 914, WHITE, 4, chain=(802, 810, 820, 830))]


gouken = scene("GOUKEN", "Ryu, you'll never find the answer you're seeking if you just proceed blindly.")
ryu_reply = scene("RYU", "Ponder my... fist?")
FIRST_STEP = ("Try moving closer to Ken. \nPressing the right button or left button will move your character in that "
              "direction. \nThe control guide marker will only appear during the initial setup.")
first_step = [item("PLAYER 1", 167, 90), item("CPU", 1834, 90),
              sf.TextItem(FIRST_STEP, 960, 257, WHITE, 4, chain=(901, 910, 920, 930))]
tutorial_run = [(0.0, []), (1.0, gouken), (1.5, gouken), (3.0, []), (3.2, ryu_reply), (4.0, ryu_reply),
                (6.0, []), (7.0, first_step), (7.5, first_step), (8.0, first_step)]
quiet_scene = narrate(tutorial_run)
subtitled = mn.Narrator(subtitles=True)
spoken_scene = [(now, s) for now, reading in tutorial_run if (s := subtitled.step(reading, now))]
first_said = ("Try moving closer to Ken. Pressing the right button or left button will move your character in that "
              "direction. The control guide marker will only appear during the initial setup.")
check("with subtitles off a story scene says nothing, and the Tutorial's instruction is said once",
      [s for _, s in quiet_scene] == [first_said], repr(quiet_scene))
check("with subtitles on each line is said with its speaker, short ones too",
      [s for _, s in spoken_scene] == ["GOUKEN. Ryu, you'll never find the answer you're seeking if you just proceed "
                                       "blindly.", "RYU. Ponder my... fist?", first_said], repr(spoken_scene))
# General Story's scenes, as logged on 2026-09-22: each line alone at (960,
# 920), no speaker, with the game's button hints coming and going below.
def story_line(line):
    return [sf.TextItem(line, 960, 920, WHITE, 4, chain=(803, 811, 821))]


HINTS = sf.TextItem("  Skip   Select Scene   Hide Subtitles", 1222, 1012, WHITE, 4, chain=(804, 812, 821))
black_moon = story_line("Four hours ago, the object nicknamed The Black Moon was spotted above Tokyo.")
satellite = story_line("But of course, our family's satellite, Red Spider-Lily is constantly monitoring it.")
general_run = [(0.0, [HINTS]), (1.0, black_moon), (1.5, black_moon), (3.0, []), (3.2, satellite),
               (4.0, satellite + [HINTS])]
general_on = mn.Narrator(subtitles=True)
spoken_general = [(now, s) for now, reading in general_run if (s := general_on.step(reading, now))]
check("General Story's lines, with no speaker, are said when subtitles are on",
      [s for _, s in spoken_general] == ["Four hours ago, the object nicknamed The Black Moon was spotted above "
                                         "Tokyo.", "But of course, our family's satellite, Red Spider-Lily is "
                                         "constantly monitoring it."], repr(spoken_general))
check("and nothing of them when subtitles are off", narrate(general_run) == [], repr(narrate(general_run)))
names_only = mn.Narrator(subtitles="names")
spoken_names = [(now, x) for now, reading in tutorial_run if (x := names_only.step(reading, now))]
check("with speaker names only each line says its speaker alone",
      [x for _, x in spoken_names] == ["GOUKEN", "RYU", first_said], repr(spoken_names))
names_general = mn.Narrator(subtitles="names")
check("and a line with no speaker says nothing",
      [x for now, reading in general_run if (x := names_general.step(reading, now))] == [])
same_speaker = [(0.0, scene("KARIN", "Well, now that we arrived.")), (1.0, []),
                (1.2, scene("KARIN", "Welcome to the girls' party."))]
again = mn.Narrator(subtitles="names")
check("the same speaker's next line says the name again",
      [x for now, reading in same_speaker if (x := again.step(reading, now))] == ["KARIN", "KARIN"])
check("a subtitle is not an Arcade ending's caption", sf.ending_summary(gouken) is None
      and sf.ending_summary([sf.TextItem("SFI Ryu", 160, 780, WHITE, 4, chain=(1, 5, 6, 7)),
                             sf.TextItem("The young challenger Ryu stands before the tournament's final opponent "
                                         "at last.", 220, 868, WHITE, 4, chain=(2, 5, 6, 7))]))
light_step = [item("Hit Ken with a light attack. \nYou can perform a light attack by pressing either the  (Light punch), "
                   "or  (Light kick). \nLight attacks are fast and recover quickly.", 960, 257)]
check("an instruction's button pictures are said as the action they stand for",
      sf.tutorial_instruction(light_step) == "Hit Ken with a light attack. You can perform a light attack by pressing "
      "either light punch, or light kick. Light attacks are fast and recover quickly.",
      repr(sf.tutorial_instruction(light_step)))
throw_tip = [sf.TextItem("TIP", 960, 344, WHITE, 4, chain=(951, 960, 970, 980)),
             sf.TextItem("Throws will bypass an opponent's guard, no matter what position they are in.\nIf you "
                         "perform a throw  (Light punch) and  (Light kick) just as the opponent attempts a throw, "
                         "you will escape.", 960, 480, WHITE, 4, chain=(952, 960, 970, 980)),
             sf.TextItem("Press any button\n", 960, 590, WHITE, 5, chain=(953, 954, 960, 970, 980))]
check("the Tutorial's tip boxes name buttons as its instructions do",
      sf.screen_summary(throw_tip) == (True, "TIP. Throws will bypass an opponent's guard, no matter what position "
                                             "they are in. If you perform a throw light punch and light kick just as "
                                             "the opponent attempts a throw, you will escape."),
      repr(sf.screen_summary(throw_tip)))
check("the brackets after a picture close without a space",
      sf.describe_inputs([("text", "either the "), ("text", " (Light "), ("picture", "punch"), ("text", "), or ")])
      == "either the (Light punch), or",
      repr(sf.describe_inputs([("text", "either the "), ("text", " (Light "), ("picture", "punch"), ("text", "), or ")])))
check("a picture's words are followed by the text's own comma without a space",
      sf.describe_inputs([("picture", "cmd_6"), ("picture", "cmd_6"), ("text", ", and jump with "), ("picture", "cmd_7"),
                          ("text", ", "), ("picture", "cmd_8"), ("text", ", and "), ("picture", "cmd_9"), ("text", ".")])
      == "forward, forward, and jump with up back, up, and up forward.",
      repr(sf.describe_inputs([("picture", "cmd_6"), ("picture", "cmd_6"), ("text", ", and jump with "),
                               ("picture", "cmd_7"), ("text", ", "), ("picture", "cmd_8"), ("text", ", and "),
                               ("picture", "cmd_9"), ("text", ".")])))
# A session whose block list has missed the text's block: quick reads find
# nothing, so after a while a full search must find it, speak from it and say
# why in the log. The log is a scratch file; tests never write to real data.
import tempfile  # noqa: E402

scratch_log = Path(tempfile.gettempdir()) / "sfv-access-test-scaleform-log.txt"
scratch_log.unlink(missing_ok=True)
mn.LOG = scratch_log
assert mn.LOG != ROOT / "snapshots" / "scaleform-log.txt"
smem = FakeMemory()
sroot = display_object(smem, 0, 0, 0, WHITE)
text_field(smem, display_object(smem, sroot, 100, 100, WHITE), 0, 0, ["Dojo"])
session = mn.Session(log_screens=False)
session.reader = sf.ScaleformText(smem, MODULE)
session.reader._scaleform_pages = []                     # missed the block
session.reader.pages_refreshed_at = _time.monotonic() + 3600   # but not old
session._next_alive_check, session._seen_text = float("inf"), True
first = session.read(now=0.0)
soon = session.read(now=1.0)
later = session.read(now=2.5)
check("a quick read that misses text is checked by a full search, and heals",
      first == [] and soon == [] and [it.text for it in later] == ["Dojo"]
      and [it.text for it in session.read(now=2.6)] == ["Dojo"], repr((first, soon, later)))
check("and the log says why", "blocks it lacks" in scratch_log.read_text(encoding="utf-8"))
scratch_log.unlink(missing_ok=True)

# On Arcade's result screen the log describes the opponent on offer that the
# reader cannot see, here a name under a hidden card, twice per visit.
amem = FakeMemory()
aroot = display_object(amem, 0, 0, 0, WHITE)
text_field(amem, display_object(amem, aroot, 68, 7, WHITE), 0, 0, ["RESULT"])
text_field(amem, display_object(amem, aroot, 272, 231, WHITE), 0, 0, ["WIN"])
text_field(amem, display_object(amem, aroot, 240, 660, WHITE), 0, 0, ["FINAL STAGE"])
text_field(amem, display_object(amem, display_object(amem, aroot, 1146, 412, WHITE, flags=0), 46, 40, WHITE),
           0, 0, ["SAGAT"])
arcade_session = mn.Session(log_screens=True)
arcade_session.reader = sf.ScaleformText(amem, MODULE)
arcade_session.reader.pages_refreshed_at = _time.monotonic() + 3600
arcade_session._next_alive_check, arcade_session._seen_text = float("inf"), True
for moment in (0.0, 0.5, 2.5, 3.0):
    arcade_session.read(now=moment)
arcade_log = scratch_log.read_text(encoding="utf-8") if scratch_log.exists() else ""
check("Arcade's result screen logs the hidden opponent twice, with why",
      arcade_log.count("arcade offer (FINAL STAGE") == 2 and "NAME 'SAGAT'" in arcade_log
      and "why parent hidden" in arcade_log and "failed" not in arcade_log, arcade_log[-400:])
scratch_log.unlink(missing_ok=True)

check("the read key names a selected song with its tick",
      mn.selection_phrase(on_next) == "Bustling Side Street. Not ticked")

# Quick reads sweep only blocks shaped like Scaleform's own.
qmem = FakeMemory()
qroot = display_object(qmem, 0, 0, 0, WHITE)
text_field(qmem, display_object(qmem, qroot, 100, 100, WHITE), 0, 0, ["Found quickly"])
qreader = sf.ScaleformText(qmem, MODULE)
check("a quick read finds text in a Scaleform block, walking first if it must",
      [it.text for it in qreader.items(quick=True)] == ["Found quickly"])
other = FakeMemory(size=0x10000)
oroot = display_object(other, 0, 0, 0, WHITE)
text_field(other, display_object(other, oroot, 100, 100, WHITE), 0, 0, ["In an engine page"])
oreader = sf.ScaleformText(other, MODULE)
check("a quick read skips pages of another shape, a full read does not",
      oreader.items(quick=True) == [] and [it.text for it in oreader.items()] == ["In an engine page"])

layered = [item("VERSION SELECT", 960, 524), item("VERSION SELECT", 232, 613), item("VERSION SELECT", 232, 613)]
check("text drawn in layers is said once", sf.landed_on([], layered) == ["VERSION SELECT"],
      repr(sf.landed_on([], layered)))
row_kenji = [item("Favorite Character", 100, 200, GOLD), item("Costume", 100, 300, GOLD), item("Kenji", 400, 300, GOLD)]
row_suit = [item("Favorite Character", 100, 200, GOLD), item("Costume", 100, 300, GOLD), item("Track Suit", 400, 300, GOLD)]
check("changing a value says only the value", sf.landed_on(row_kenji, row_suit) == ["Track Suit"],
      repr(sf.landed_on(row_kenji, row_suit)))
check("W placeholders are recognised", sf.is_placeholder("WWWWWWWWyWWWWWWWW")
      and sf.is_placeholder("WWWWWWWWWWWWWWWW\n") and not sf.is_placeholder("WWE NETWORK")
      and not sf.is_placeholder("Wow"))
check("the description line's short placeholder is recognised", sf.is_placeholder("www")
      and not sf.is_placeholder("ww") and not sf.is_placeholder("WWW") and not sf.is_placeholder("wow"))
sound = [item("Sound Settings", 157, 199), item("www", 110, 992)]
check("the description line's placeholder is not said",
      sf.landed_on([item("Sound Settings", 157, 199), item("Adjust volume settings.", 110, 992)],
                   [it for it in sound if it.shown]) == [])

# A paragraph read while the game writes it holds stale heap pointers: it must
# end in its terminator, with no null before it, or the field waits a read.
mem = FakeMemory()
root = display_object(mem, 0, 0, 0, WHITE)
half_done = text_field(mem, root, 799, 191, ["Halloween Event"])
cut_short = text_field(mem, root, 799, 300, ["Halloween Event"])
nulls = text_field(mem, root, 799, 400, ["Sep 30, 2026 - Oct 31, 2026"])
whole = text_field(mem, root, 799, 452, ["Fighting Chance\r"])
def paragraph_chars(docview):
    styled = mem.ptr(docview + sf.DOCVIEW_TEXT)
    para = mem.ptr(mem.ptr(styled + sf.TEXT_PARAGRAPHS))
    return para, mem.ptr(para + sf.PARAGRAPH_CHARS)
para, chars = paragraph_chars(half_done)
mem.buf[chars - HEAP : chars - HEAP + 4] = "萸㼘".encode("utf-16-le")
mem.put(para + sf.PARAGRAPH_SIZE, "<Q", 2)
para, chars = paragraph_chars(cut_short)
mem.put(para + sf.PARAGRAPH_SIZE, "<Q", 5)
para, chars = paragraph_chars(nulls)
mem.buf[chars - HEAP : chars - HEAP + 8] = struct.pack("<Q", 0x000001B13F188458)
para, chars = paragraph_chars(whole)
mem.put(para + sf.PARAGRAPH_SIZE, "<Q", len("Fighting Chance\r"))   # as "ZANGIEF\r" counts
reader = sf.ScaleformText(mem, MODULE)
check("a paragraph without its terminator is refused",
      reader.field_text(half_done) is None and reader.field_text(cut_short) is None)
check("a paragraph with a null inside it is refused", reader.field_text(nulls) is None)
check("a paragraph ending in a carriage return is kept", reader.field_text(whole) == "Fighting Chance")

# The choice rule has to stay off things that merely look like two buttons.
mem = FakeMemory()
root = display_object(mem, 0, 0, 0, WHITE)
banner = display_object(mem, root, 799, 191, WHITE)
date = display_object(mem, banner, 0, 0, WHITE, children=3)
layer = display_object(mem, date, 0, 0, WHITE)
text_field(mem, layer, 0, 0, ["Aug 31, 2026 - Sep 30, 2026"])
title = display_object(mem, banner, 0, 261, WHITE, children=2)
text_field(mem, title, 0, 0, ["UPGRADE KIT AVAILABLE NOW"])
check("long labels are never a choice", not any(it.chosen for it in sf.ScaleformText(mem, MODULE).items()))

mem = FakeMemory()
root = display_object(mem, 0, 0, 0, WHITE)
pair = display_object(mem, root, 500, 500, WHITE)
text_field(mem, display_object(mem, pair, 0, 0, WHITE, children=4), 0, 0, ["ON"])
text_field(mem, display_object(mem, pair, 200, 0, WHITE, children=2), 0, 0, ["OFF"])
check("more layers without deeper nesting is not a choice",
      not any(it.chosen for it in sf.ScaleformText(mem, MODULE).items()))

mem = FakeMemory()
root = display_object(mem, 0, 0, 0, WHITE)
menu = display_object(mem, root, 0, 0, WHITE)
text_field(mem, display_object(mem, menu, 400, 200, GOLD), 0, 0, ["ARCADE"])
row = display_object(mem, root, 900, 600, WHITE)
button = display_object(mem, row, 0, 0, WHITE, children=6)
text_field(mem, display_object(mem, button, 0, 0, WHITE), 0, 0, ["Yes"])
text_field(mem, display_object(mem, row, 200, 0, WHITE, children=2), 0, 0, ["No"])
check("gold elsewhere does not stop a choice being found",
      [it.text for it in sf.ScaleformText(mem, MODULE).items() if it.chosen] == ["Yes"])


# Survival's Battle Supplement screen, every text as read live from the user's
# run on 2026-09-15, stage 1 of Easy: the supplement list down the middle, the
# spending panel on the left, the fight just won on the right, and the fight's
# own HUD left over at the top.
def survival(gain="+ 13900", took="0:00'31''616", next_stage="Next Stage 2", parameter=True):
    rows = [("9999999", 593, 78), ("STAGE ", 1327, 78), ("00", 894, 81), ("CPU", 1099, 83),
            ("PLAYER 1", 167, 88), ("Konggster", 1233, 120), ("EASY", 1840, 120),
            ("STAGE 1 ", 1031.6, 122), ("TIME", 960, 180), ("BATTLE SUPPLEMENT", 673, 199),
            ("Selected Supplement", 174, 206), ("9:59:59.99", 960, 206), ("CPU Level 2", 1812.5, 226.4),
            ("SCORE", 180, 246), ("13900", 498, 248),
            ("Do not use a Supplement", 210, 277), ("0", 498, 279),
            ("Health Recovery: Medium", 803, 302), ("-9000", 1264, 302), ("13900", 258, 311),
            ("TIME", 1580, 327.8), (took, 1553.5, 330.8),
            ("Critical Gauge Boost 2", 803, 344), ("-3000", 1264, 344),
            ("Selected Battle Items", 174, 361), (gain, 1787.3, 366.2),
            ("V-Gauge Boost", 803, 386), ("-1000", 1264, 386),
            ("SCORE", 1566.2, 407.6), (" 13900", 1779.7, 410.5),
            ("Attack Power Up", 803, 428), ("-2000", 1264, 428),
            ("Defense Up 3", 803, 470), ("-6000", 1264, 470),
            ("Double Down 1", 803, 512), ("-5000", 1264, 512),
            ("  Open Save Menu", 1310, 948), (next_stage, 1041.7, 976.8),
            ("Choose not to use any Supplements.", 110, 992)]
    if parameter:
        rows += [("Parameter Increase", 174, 593), ("+999%", 427, 639)]
    out = [item(text, x, y) for text, x, y in rows]
    out.append(sf.TextItem("Do not use a Supplement", 803, 260, GOLD, 5))
    return out


check("the supplement screen is said as one sentence, the fight and what comes next",
      sf.survival_summary(survival()) ==
      "Stage 1 cleared. Time 31.616 seconds. Score for the stage 13900. Next stage 2. CPU level 2",
      repr(sf.survival_summary(survival())))
check("it waits for the whole panel rather than growing as it arrives",
      sf.survival_summary(survival(gain="")) is None and sf.survival_summary(survival(took="")) is None
      and sf.survival_summary(survival(next_stage="")) is None)
check("no survival summary elsewhere", sf.survival_summary(on_story) is None
      and not sf.survival_details(on_story))
check("the read key gives the spending panel",
      sf.survival_details(survival()) == [
          "Total score 13900, to spend", "Selected Supplement: Do not use a Supplement, costing 0", "Score left 13900",
          "Selected Battle Items: none", "Parameter Increase +999%"],
      repr(sf.survival_details(survival())))
asked: list = []
check("health goes into the summary when the bars can be read",
      sf.survival_summary(survival(), "Health 62 percent") ==
      "Stage 1 cleared. Health 62 percent. Time 31.616 seconds. Score for the stage 13900. Next stage 2. CPU level 2",
      repr(sf.survival_summary(survival(), "Health 62 percent")))
check("and the sentence is the same as before when they cannot",
      sf.survival_summary(survival(), None) == sf.survival_summary(survival()))
# The reading costs a screen capture, so it is asked for on that screen alone.
asked.clear()
mn.Narrator(health=lambda: asked.append("asked") or 0.5).step(survival(), 0.5)
on_supplements = list(asked)
asked.clear()
mn.Narrator(health=lambda: asked.append("asked") or 0.5).step(on_story, 0.5)
check("the narrator asks for a reading on that screen and nowhere else",
      on_supplements == ["asked"] and asked == [], repr((on_supplements, asked)))

# The health is the run's own number, read from memory, so it is there at
# once: the sentence is said as the screen arrives, with the selection after.
SENTENCE = ("Stage 1 cleared. Health {} percent. Time 31.616 seconds. "
            "Score for the stage 13900. Next stage 2. CPU level 2")
straight = mn.Narrator(health=lambda: 645 / 975)
heard = [said for said in [straight.step(survival(), t / 10) for t in range(0, 30, 2)] if said]
check("the sentence is said at once with the run's health, then the selection",
      heard == [SENTENCE.format(66) + ". Do not use a Supplement"], repr(heard))

# Finding the run takes a moment the first time; the sentence waits for it,
# and the selection is said meanwhile.
finding = iter([None, None, None, 711 / 975])
waiting = mn.Narrator(health=lambda: next(finding, 711 / 975))
heard = [said for said in [waiting.step(survival(), t / 10) for t in range(0, 30, 2)] if said]
check("the sentence waits while the run is being found, then says it once",
      heard == ["Do not use a Supplement", SENTENCE.format(73)], repr(heard))

# If the run is never found, the sentence goes without health, not with 0.
missing = mn.Narrator(health=lambda: None)
heard = [said for said in [missing.step(survival(), t / 10) for t in range(0, 60, 2)] if said]
check("with no run found the sentence is said without health after a wait",
      heard == ["Do not use a Supplement", SENTENCE.replace("Health {} percent. ", "")], repr(heard))

# Should the run's health change while the screen shows, its sentence is
# not said again for it.
level = [645 / 975]
steady = mn.Narrator(health=lambda: level[0])
heard = [s for s in [steady.step(survival(), t / 10) for t in range(0, 20, 2)] if s]
level[0] = 1.0
heard += [s for s in [steady.step(survival(), t / 10) for t in range(20, 40, 2)] if s]
check("a change of health on the supplement screen does not repeat its sentence",
      heard == [SENTENCE.format(66) + ". Do not use a Supplement"], repr(heard))



# The run is made as Survival's tips screen shows, so it is looked for then.
asked.clear()
tips = [item("SURVIVAL MODE TIPS", 200, 100)]
mn.Narrator(health=lambda: asked.append("asked") or None).step(tips, 0.5)
check("Survival's tips screen starts the search for the run", asked == ["asked"], repr(asked))

check("the run's two numbers give a share, and nonsense gives nothing",
      abs(mn.survival_share(struct.pack("<2i", 645, 975)) - 645 / 975) < 1e-9
      and mn.survival_share(struct.pack("<2i", 0, 0)) is None
      and mn.survival_share(struct.pack("<2i", 1200, 975)) is None
      and mn.survival_share(struct.pack("<2i", 5, 999999)) is None
      and mn.survival_share(None) is None and mn.survival_share(b"\x01") is None)

check("a first stage says no stage cleared, and the parameter increase can be missing",
      sf.survival_summary(survival(next_stage="Next Stage 1")) ==
      "Time 31.616 seconds. Score for the stage 13900. Next stage 1. CPU level 2"
      and "Parameter Increase +999%" not in sf.survival_details(survival(parameter=False)),
      repr(sf.survival_summary(survival(next_stage="Next Stage 1"))))


# Survival's Battle Items screen, as read live on 2026-09-15: the items with
# how many are held, and a description line saying what the selected one does.
def battle_items(selected="Grapes", description="Eat one to recover a little health."):
    rows = [("Battle Items", 673, 199), ("Selected Supplement", 174, 206),
            ("SCORE", 180, 246), ("13900", 498, 248),
            ("Do not use a Supplement", 210, 277), ("0", 498, 279),
            ("Grapes", 803, 344), ("x2", 1264, 344),
            ("Selected Battle Items", 174, 361),
            ("Kanzuki-ryu Scroll", 803, 386), ("x1", 1264, 386),
            ("Do not use any Battle Items", 210, 401),
            ("Masters Guide", 803, 512), ("x4", 1264, 512),
            ("Next Stage 2", 1041.7, 976.8), (description, 110, 992)]
    out = [item(text, x, y) for text, x, y in rows if text != selected]
    out.append(sf.TextItem(selected, 803, 260, GOLD, 5))
    return out


described = mn.Narrator()
grapes = battle_items()
heard = [(t, said) for t, said in
         [(t, described.step(grapes, t)) for t in (0.0, 0.2, 0.4, 0.6, 0.9, 1.2)] if said]
check("an item's description follows its name after a moment, once",
      [said for _t, said in heard] == ["Grapes", "Eat one to recover a little health."]
      and heard[1][0] >= 0.5, repr(heard))


# A recovery is applied as the next stage starts, when the player says Yes on
# the Battle Items screen (645 to 975 of 975 at 18:45:22 on 2026-09-28), and
# the user asked to hear it then: "Health now at 100 percent".
def run_through(levels, fight_at=3.2):
    """What a narrator says over the supplement and Battle Items screens, then the fight.

    `levels` gives the run's health: on the screens, then from `fight_at`.
    """
    level = [levels[0]]
    narrator = mn.Narrator(health=lambda: level[0], health_known=lambda: level[0])
    fight = [item("PLAYER 1", 200, 100)]
    heard = []
    for t in range(0, 20, 2):
        heard.append(narrator.step(survival(), t / 10))
    for t in range(20, 32, 2):
        heard.append(narrator.step(battle_items(), t / 10))
    level[0] = levels[1]
    for t in range(0, 30, 2):
        heard.append(narrator.step(fight, fight_at + t / 10))
    return [h for h in heard if h]


heard = run_through((645 / 975, 1.0))
check("a recovery applied as the stage starts is said once, with the new health",
      heard.count("Health now at 100 percent") == 1,
      repr(heard))

def fading(levels):
    """As `run_through`, the recovery landing while the Battle Items screen still shows."""
    level = [levels[0]]
    narrator = mn.Narrator(health=lambda: level[0], health_known=lambda: level[0])
    heard = [narrator.step(survival(), t / 10) for t in range(0, 20, 2)]
    heard += [narrator.step(battle_items(), t / 10) for t in range(20, 26, 2)]
    level[0] = levels[1]
    heard += [narrator.step(battle_items(), t / 10) for t in range(26, 32, 2)]
    heard += [narrator.step([item("PLAYER 1", 200, 100)], 3.2 + t / 10) for t in range(0, 30, 2)]
    return [h for h in heard if h]


heard = fading((350 / 1000, 550 / 1000))
check("a recovery landing as the Battle Items screen fades is still said",
      heard.count("Health now at 55 percent") == 1, repr(heard))
heard = run_through((645 / 975, 645 / 975))
check("with nothing bought, starting the stage says nothing about health",
      not any("Health now" in h for h in heard), repr(heard))
heard = run_through((645 / 975, 300 / 975))
check("losing health is not a recovery", not any("Health now" in h for h in heard), repr(heard))
heard = run_through((645 / 975, 1.0), fight_at=40.0)
check("a rise long after the screens, as a new run starting, says nothing",
      not any("Health now" in h for h in heard), repr(heard))

# Moving on before it is due drops it: only the new name is said.
moving = mn.Narrator()
quick = [said for said in [moving.step(battle_items(), 0.0), moving.step(battle_items(), 0.2),
                           moving.step(battle_items(selected="Masters Guide",
                                                     description="Study to earn more score."), 0.4),
                           moving.step(battle_items(selected="Masters Guide",
                                                    description="Study to earn more score."), 0.6)] if said]
check("moving on before it is due says the next name instead",
      quick == ["Grapes", "Masters Guide"], repr(quick))


# The screen a Survival run ends on, read live on 2026-09-15 from a run lost
# at stage 7: labels down the left with their values under them, every
# opponent with the time that fight took down the right.
def survival_result_screen(stages="6", clear_time="-:--'--''---", record=True):
    rows = [("RESULT", 68, 7), ("Match History\n", 1441.6, 158.6), ("SURVIVAL", 100, 173.3),
            ("0:00'31''616", 1703.2, 212.7), ("EASY", 107.5, 216.7), ("CHUN-LI", 1523.5, 216.7),
            ("Konggster", 298.9, 236.4), ("0:00'33''150", 1696.4, 252.1), ("VEGA", 1516.7, 256.1),
            ("0:00'28''150", 1689.6, 291.5), ("SAGAT", 1509.9, 295.4),
            ("STAGES CLEARED\n", 122.9, 311.2), ("0:00'27''950", 1682.7, 330.9), ("LUKE", 1503.1, 334.8),
            (stages, 492.7, 350.6), ("0:00'27''200", 1675.9, 370.3), ("CLEAR TIME\n", 133.8, 374.2),
            ("G", 1496.2, 374.2), (clear_time, 502.5, 407.7), ("0:00'30''666", 1669.1, 409.7),
            ("KOLIN", 1489.4, 413.6), ("0:00'34''400", 1662.3, 449.1), ("SCORE\n", 147.4, 453),
            ("E. HONDA", 1482.6, 453), ("69014", 518.7, 501.3), ("Press any button\n", 960, 1006)]
    out = [item(text, x, y) for text, x, y in rows]
    if record:
        out.append(item("NEW", 527.4, 487.5))
    return out


check("a lost run says how far it got and what it scored, and that a button is wanted",
      sf.survival_result_summary(survival_result_screen()) ==
      "Survival result, EASY. Stages cleared 6. Score 69014, a new record. Press any button",
      repr(sf.survival_result_summary(survival_result_screen())))
check("a finished run says its clear time, and an ordinary score is not a record",
      sf.survival_result_summary(survival_result_screen(stages="10", clear_time="0:03'51''300", record=False)) ==
      "Survival result, EASY. Stages cleared 10. Clear time 3 minutes 51.300 seconds. Score 69014. "
      "Press any button",
      repr(sf.survival_result_summary(survival_result_screen(stages="10", clear_time="0:03'51''300",
                                                             record=False))))
check("the read key adds every opponent and the time that fight took",
      sf.survival_result(survival_result_screen())[3:-1] == [
          "CHUN-LI 31.616 seconds", "VEGA 33.150 seconds", "SAGAT 28.150 seconds", "LUKE 27.950 seconds",
          "G 27.200 seconds", "KOLIN 30.666 seconds", "E. HONDA 34.400 seconds"],
      repr(sf.survival_result(survival_result_screen())[3:-1]))
check("nothing of it elsewhere", sf.survival_result_summary(on_story) is None
      and not sf.survival_result(survival()) and sf.survival_summary(survival_result_screen()) is None)


# A Battle Lounge's chat log, one field at the top right holding every entry
# newest first, as read live on 2026-09-15 from the user's room.
CHAT_LOG = ("[11:45 PM] jamestoh\n  Thanks for the match!\n"
            "[11:45 PM] jamestoh\n  Let's have a good match!\n"
            "[11:40 PM] jamestoh and Konggster have begun a match.\n"
            "[11:34 PM] jamestoh has entered the room.\n")


def lounge(log=CHAT_LOG):
    return [item("Konggster", 421, 65), item("READY", 197, 67), item(log, 1140, 68),
            item("1 WIN", 810, 85), item("Private Slots", 91, 290)]


check("a lounge's chat reads as who said what, newest first",
      sf.lounge_chat(lounge()) == [
          "jamestoh says, Thanks for the match!", "jamestoh says, Let's have a good match!",
          "jamestoh and Konggster have begun a match.", "jamestoh has entered the room."],
      repr(sf.lounge_chat(lounge())))
check("no chat elsewhere", sf.lounge_chat(on_story) == [])

# What is in the log on arriving is history; what arrives after it is said.
arriving = mn.Narrator()
said = [s for s in [arriving.step(lounge(), 0.0), arriving.step(lounge(), 0.5)] if s]
check("the log already there is not read out on arriving", said == [], repr(said))
spoken = arriving.step(lounge("[11:46 PM] jamestoh\n  Nice one!\n" + CHAT_LOG), 1.0)
check("a new line is said as it arrives", spoken == "jamestoh says, Nice one!", repr(spoken))
both = arriving.step(lounge("[11:47 PM] jamestoh\n  Again?\n[11:46 PM] Konggster\n  Sure\n"
                            "[11:46 PM] jamestoh\n  Nice one!\n" + CHAT_LOG), 1.5)
check("two lines at once are said oldest first",
      both == "Konggster says, Sure. jamestoh says, Again?", repr(both))


# A lounge match's end, read live on 2026-09-15 from the user's room: the
# banner across the middle of the stage, then a result screen showing the
# player's own side alone with the room's running score on the right.
def lounge_result(outcome="WIN", losses="0 LOSSES", totals=True):
    rows = [("RESULT", 68, 7), ("PLAYER 2", 261.9, 155.6), (outcome, 274, 231.4),
            ("Konggster", 290.2, 319.1), ("I'm Too Sexy for This Battle", 165.4, 331.9),
            ("PLAYER\n", 226.2, 1000.6)]
    if totals:
        rows += [("YOU", 1432, 129), ("TOTAL", 1813.1, 236.4), ("1 WIN", 1804, 306.3),
                 (losses, 1796, 352.6), ("First To 10", 1787.3, 402.8)]
    return [item(text, x, y) for text, x, y in rows]


check("a match's end is said as the game puts it across the stage",
      sf.match_banner([item("YOU LOSE", 960, 520)]) == "YOU LOSE"
      and sf.match_banner([item("YOU WIN", 960, 540)]) == "YOU WIN")
check("a name in the corner is not a banner", sf.match_banner([item("YOU WIN", 100, 540)]) is None
      and sf.match_banner(on_story) is None)
check("a lounge result says how it went, the room's score and the rule",
      sf.online_result_summary(lounge_result()) == "You win. Total 1 win, 0 losses. First To 10"
      and sf.online_result_summary(lounge_result("LOSE", "3 LOSSES")) ==
      "You lose. Total 1 win, 3 losses. First To 10",
      repr(sf.online_result_summary(lounge_result("LOSE", "3 LOSSES"))))
check("it waits for the totals rather than growing as the screen fills in",
      sf.online_result_summary(lounge_result(totals=False)) is None)
check("the offline result screen still reads its own way",
      sf.online_result_summary(on_story) is None
      and sf.screen_summary(lounge_result())[1] == "You win. Total 1 win, 0 losses. First To 10")

# Online, both sides carry a Fighter ID and nothing says which is the player's.
# The user played a friend from the second player side on 2026-09-15 and heard
# their own fighter, AKIRA, called the opponent.
online_versus = versus_screen(left="CAMMY", right="AKIRA", versions=("II - TSUTENDA", "I - OTOKO NO SENAKA"),
                              stage="The Grid", players=("jamestoh", "Konggster"))
check("an online VS screen names both sides with whose they are",
      sf.versus_summary(online_versus) ==
      "jamestoh, CAMMY, V-Skill 1, V-Trigger 1. Konggster, AKIRA, V-Skill 2, V-Trigger 1. The Grid.",
      repr(sf.versus_summary(online_versus)))
check("knowing whose game it is, only the opponent is named, from either side",
      sf.versus_summary(online_versus, me="Konggster") ==
      "Opponent, jamestoh, CAMMY, V-Skill 1, V-Trigger 1. The Grid."
      and sf.versus_summary(online_versus, me="jamestoh") ==
      "Opponent, Konggster, AKIRA, V-Skill 2, V-Trigger 1. The Grid.",
      repr(sf.versus_summary(online_versus, me="Konggster")))
check("a Fighter ID that is on neither side names both, as not knowing does",
      sf.versus_summary(online_versus, me="somebody else") == sf.versus_summary(online_versus))
check("the main menu's card is where the player's own Fighter ID is learnt",
      sf.player_card([item("Konggster", 1379, 53)]) == "Konggster"
      # The main menu fixture carries the card, as the real screen does.
      and sf.player_card(on_story) == "Dengster"
      # A name anywhere else, such as a lounge's list of players, is not it.
      and sf.player_card([item("Konggster", 421, 65)]) is None
      and sf.player_card(online_versus) is None)
# Arcade puts the player's Fighter ID on that row and REWARD on the CPU's side.
arcade_versus = versus_screen(right="ABIGAIL", players=("Konggster", "REWARD"))
check("in Arcade the word REWARD is not taken for the CPU's name",
      sf.versus_summary(arcade_versus, me="Konggster") ==
      "Opponent, ABIGAIL, V-Skill 1, V-Trigger 1. Metro City Bay Area."
      and sf.versus_summary(arcade_versus) == "Opponent, ABIGAIL, V-Skill 1, V-Trigger 1. Metro City Bay Area.",
      repr((sf.versus_summary(arcade_versus, me="Konggster"), sf.versus_summary(arcade_versus))))
check("against the CPU, with nobody named, the far side is still the opponent",
      sf.versus_summary(versus_screen()) ==
      "Opponent, ABIGAIL, V-Skill 1, V-Trigger 1. Metro City Bay Area.",
      repr(sf.versus_summary(versus_screen())))


# Versus against the CPU from the right: the user chose CPU VS PLAYER 1 on
# 2026-09-28 and heard their own Guile called the opponent. The list's
# selected entry says the side, the VS screen names the other one, and the
# main menu puts the player back on the left.
def side_list(chosen):
    return [item(text, 503, y, GOLD if text == chosen else (0.27, 0.27, 0.27, 1.0))
            for text, y in (("PLAYER 1 VS PLAYER 2", 274), ("PLAYER 1 VS CPU", 316), ("CPU VS PLAYER 1", 358))]


check("the Versus list says which side each choice puts the player on",
      sf.versus_side_choice(side_list("CPU VS PLAYER 1")) == 1
      and sf.versus_side_choice(side_list("PLAYER 1 VS CPU")) == 0
      and sf.versus_side_choice(on_story) is None)
check("from the right, the VS screen names the fighter on the left as the opponent",
      sf.versus_summary(versus_screen(left="KEN", right="GUILE"), side=1).startswith("Opponent, KEN,"),
      repr(sf.versus_summary(versus_screen(left="KEN", right="GUILE"), side=1)))
sided = mn.Narrator()
sided.step(side_list("PLAYER 1 VS CPU"), 0.0)
sided.step(side_list("CPU VS PLAYER 1"), 0.5)
chosen = sided.player_side
heard = [said for said in [sided.step(versus_screen(left="KEN", right="GUILE"), t / 10) for t in range(10, 40, 2)] if said]
sided.step([item("ARCADE", 200, 300, GOLD)], 5.0)
check("the narrator keeps the side chosen, names the right opponent, and the main menu resets it",
      chosen == 1 and heard and heard[0].startswith("Opponent, KEN,") and sided.player_side == 0,
      repr((chosen, heard, sided.player_side)))
# The battle's settings know the side even when the mod was started after the
# list was chosen, as it was on 2026-09-28; asked on the VS screen, they win.
told = mn.Narrator(side=lambda: 1)
heard = [said for said in [told.step(versus_screen(left="KEN", right="GUILE"), t / 10) for t in range(0, 30, 2)] if said]
check("the side the game has is used on the VS screen, with no list seen",
      told.player_side == 1 and heard and heard[0].startswith("Opponent, KEN,"), repr((told.player_side, heard)))
unsure = mn.Narrator(side=lambda: None)
unsure.step(side_list("CPU VS PLAYER 1"), 0.0)
unsure.step(versus_screen(left="KEN", right="GUILE"), 0.5)
check("when the game's settings cannot say, the side chosen in the list stands",
      unsure.player_side == 1, repr(unsure.player_side))
check("online, the side carrying the player's own Fighter ID is theirs",
      sf.versus_my_side(online_versus, "jamestoh") in (0, 1)
      and sf.versus_my_side(online_versus, "Konggster") == 1 - sf.versus_my_side(online_versus, "jamestoh")
      and sf.versus_my_side(online_versus, "somebody else") is None
      and sf.versus_my_side(online_versus, None) is None)


# Arcade's result screens, read live on 2026-09-16: after a fight, and after
# the bonus stage, each row's points a line lower and further right.
def arcade_scores(bonus=False, total=True):
    if bonus:
        rows = [("RESULT", 68, 7), ("x12", 265.2, 385.1), ("6000", 573.1, 424.4), ("NEXT STAGE", 240, 660.1),
                ("SCORE", 281.7, 830.2), ("+6000", 648.3, 850.9), ("168270", 658.8, 910)]
    else:
        rows = [("RESULT", 68, 7), ("PLAYER 1", 259.4, 155.6), ("WIN", 271.8, 231.4),
                ("REWARD", 110.9, 385.1), ("22140", 480.8, 424.4), ("TIME", 122, 448.1), ("1000", 492, 487.5),
                ("VITALITY", 132.8, 509.1), ("440", 502.7, 548.5), ("STRAIGHT VICTORY", 154.7, 633.2),
                ("NEXT STAGE", 240, 660.1), ("6000", 524.6, 672.6), ("400", 535.7, 735.6),
                ("SCORE", 189.4, 830.2), ("+29980", 556, 850.9), ("158650", 566.5, 910)]
    return [item(text, x, y) for text, x, y in rows if total or text != rows[-1][0]]


check("Arcade's result screen says each score and the total, leaving vitality out",
      sf.arcade_result_summary(arcade_scores()) ==
      "REWARD 22140. TIME 1000. STRAIGHT VICTORY 6000. Score plus 29980, total 158650",
      repr(sf.arcade_result_summary(arcade_scores())))
check("after the bonus stage it says the barrels broken",
      sf.arcade_result_summary(arcade_scores(bonus=True)) == "12 barrels, 6000. Score plus 6000, total 168270",
      repr(sf.arcade_result_summary(arcade_scores(bonus=True))))
check("it waits for the total, which arrives last",
      sf.arcade_result_summary(arcade_scores(total=False)) is None)
check("nothing of it elsewhere", sf.arcade_result_summary(on_story) is None
      and sf.arcade_result_summary(lounge_result()) is None)

# Before the final stage the scores and FINAL STAGE are one sentence, and the
# opponent's card follows. Heard on 2026-09-16 as "FINAL STAGE. M. BISON.
# 28000", the card's REWARD dropped for appearing inside "REWARD 26890".
final_scores = arcade_scores() + [item("FINAL STAGE", 240, 700)]
final_scores = [it for it in final_scores if it.text != "NEXT STAGE"]
card = [sf.TextItem("M. BISON", 1192, 452, GOLD, 5), sf.TextItem("REWARD", 1255, 511, GOLD, 5),
        sf.TextItem("28000", 1406, 511, GOLD, 5)]
heard = narrate([(0.0, final_scores + card), (0.5, final_scores + card), (1.0, final_scores + card)])
check("the final opponent's card keeps its REWARD after a score line that has one",
      [s for _, s in heard][-1:] and "M. BISON. REWARD. 28000" in [s for _, s in heard][-1], repr(heard))


# Oro's Character Story, as read live on 2026-09-17: four chapters, a fight's
# opponent drawn just above its "VS", an epilogue with a title alone, one
# chapter with nothing but its number, and the profile on the right.
def oro_story(selected):
    rows = [(1, "1", 517, 155), (1, "Apprentice Alley", 580, 180), (1, "ROSE", 633, 228), (1, "VS", 581, 232),
            (2, "2", 517, 310), (3, "3", 517, 465), (3, "Apprentice Alley", 580, 490),
            (3, "DHALSIM", 633, 538), (3, "VS", 581, 542), (4, "4", 517, 620), (4, "Epilogue", 633, 693)]
    out = [item("Character Story", 157, 243, GOLD)]
    out += [item(text, x, y, GOLD if n == selected else GREY) for n, text, x, y in rows]
    out += [item("ORO", 1197.7, 649.3), item("Height : 5'3\"", 1197.7, 739.3),
            item("Job / Affiliation : Hermit", 1197.7, 803.3)]
    return out


check("a story chapter is a sentence, the opponent after versus",
      [sf.story_chapter(oro_story(n)) for n in (1, 2, 3, 4)] == [
          "Chapter 1, Apprentice Alley, versus ROSE", "Chapter 2", "Chapter 3, Apprentice Alley, versus DHALSIM",
          "Chapter 4, Epilogue"],
      repr([sf.story_chapter(oro_story(n)) for n in (1, 2, 3, 4)]))
check("a locked chapter says so",
      sf.story_chapter([item("1", 517, 155, GOLD), item("???", 580, 180, GOLD)]) == "Chapter 1, locked")
moving = narrate([(0.0, oro_story(1)), (0.5, oro_story(2)), (1.0, oro_story(3)), (1.5, oro_story(4))])
check("moving through them says each chapter's sentence",
      [s for _, s in moving][1:] == ["Chapter 2", "Chapter 3, Apprentice Alley, versus DHALSIM", "Chapter 4, Epilogue"],
      repr(moving))
check("the read key's profile is the fighter and their lines",
      sf.story_profile(oro_story(3)) == ["ORO", "Height: 5'3\"", "Job / Affiliation: Hermit"],
      repr(sf.story_profile(oro_story(3))))
check("no chapter elsewhere", sf.story_chapter(on_story) is None and sf.story_profile(on_story) == [])

# Screen Settings' Screen Brightness, built as the game builds it: the row's
# label, and beside it a track of ten empty cells 28 pixels apart with two
# groups laid over it, one showing, each with a marker and a filled cell per
# level at the track's places. No text gives the level.
def brightness_row(level, other_level=None, beside=None):
    mem = FakeMemory(size=0x21000)
    root = display_object(mem, 0, 0, 0, WHITE)
    screen = display_object(mem, root, 0, 0, WHITE)
    row = display_object(mem, screen, 0, 0, WHITE)
    label = display_object(mem, row, 613, 521, WHITE)
    text_field(mem, label, 0, 0, ["Screen Brightness"], tint=GOLD)
    holder = display_object(mem, row, 630, 529, WHITE)
    slider = display_object(mem, holder, 0, -10, WHITE)
    track = [display_object(mem, slider, 28 * n, 10, WHITE) for n in range(10)]
    groups = []
    for shown, count in ((False, other_level if other_level is not None else level), (True, level)):
        group = display_object(mem, slider, 0, 10, WHITE, flags=1 if shown else 0)
        cells = [display_object(mem, group, 28 * count - 30, 0, WHITE)]
        cells += [display_object(mem, group, 28 * n, 0, WHITE) for n in range(count)]
        set_children(mem, group, cells)
        groups.append(group)
    set_children(mem, slider, track + groups)
    set_children(mem, holder, [slider])
    set_children(mem, row, [label, holder])
    if beside:
        text_field(mem, display_object(mem, row, 1058, 525, WHITE), 0, 0, [beside])
    return mem, sf.ScaleformText(mem, MODULE)


_, bright_reader = brightness_row(8)
bright = bright_reader.items()
check("a slider of cells gives its row the level as a note",
      [(it.text, it.note) for it in bright if it.selected] == [("Screen Brightness", "8 of 10")],
      repr([(it.text, it.note) for it in bright if it.selected]))
check("only the group showing is counted, not the one hidden under it",
      [it.note for it in brightness_row(8, other_level=5)[1].items() if it.selected] == ["8 of 10"])
check("a row that says its value in words is left alone",
      [it.note for it in brightness_row(8, beside="ON")[1].items() if it.text == "Screen Brightness"] == [""])
_, lower = brightness_row(5)
_, higher = brightness_row(8)
check("arriving says the level, and changing it says the new one",
      sf.landed_on([], lower.items()) == ["Screen Brightness", "5 of 10"]
      and sf.landed_on(lower.items(), higher.items()) == ["8 of 10"],
      repr((sf.landed_on([], lower.items()), sf.landed_on(lower.items(), higher.items()))))


# The Message Log, as read live on 2026-09-22: every row a text of two lines
# in the same column, nothing gold, and the row the cursor is on marked only
# by sitting one step deeper in the tree than the rest.
MESSAGES = [("[Sep 18, 2026, 10:22:58 PM]", "You received 2 Fortune Ticket(s)."),
            ("[Sep 16, 2026, 11:57:48 PM]", "[Special Artwork: BENGUS] has been added to the Gallery."),
            ("[Sep 16, 2026, 11:57:48 PM]", "[SFV G] has been added to the Gallery."),
            ("[Sep 16, 2026, 1:46:58 AM]", "F.A.N.G: Reached Lv.19.")]


def message_log(cursor=2, deeper=True):
    out = [item("All", 694, 175), item("Past Notices, News, and the tutorial can be viewed once again.", 110, 992)]
    for n, (when, what) in enumerate(MESSAGES):
        text = f"{when}\n{what}"
        # The chain stands in for the tree: the row the cursor is on has one
        # more object above its text than the others do.
        chain = (100 + n, 50, 40, 30) if n != cursor or not deeper else (100 + n, 60, 50, 40, 30)
        out.append(sf.TextItem(text, 316, 236 + 73 * n, WHITE, len(chain), chain=chain))
    # A real read marks the rows as it builds them; here it is done by hand.
    sf.mark_message_log(out)
    return out


check("the message the cursor is on is the one sitting deeper",
      [" ".join(it.text.split()) for it in message_log() if it.selected] ==
      ["[Sep 16, 2026, 11:57:48 PM] [SFV G] has been added to the Gallery."],
      repr([it.text for it in message_log() if it.selected]))
check("with every row alike, nothing is marked rather than guessed",
      not any(it.selected for it in message_log(deeper=False)))
check("the entry is what it says and when it arrived",
      sf.message_log_entry(message_log()) ==
      ("[SFV G] has been added to the Gallery.", "September 16, 2026, 11:57 PM"),
      repr(sf.message_log_entry(message_log())))
heard = narrate([(0.0, message_log(0)), (0.5, message_log(1)), (1.0, message_log(2))])
check("moving says what each message says, without the date",
      [s for _, s in heard] == ["You received 2 Fortune Ticket(s).",
                                "[Special Artwork: BENGUS] has been added to the Gallery.",
                                "[SFV G] has been added to the Gallery."], repr(heard))
check("no messages elsewhere", sf.message_log_rows(on_story) == []
      and sf.message_log_entry(on_story) is None)


# The coin the Message Log draws, named "fm" there and "icon_FM" elsewhere,
# with the game's own "FM" written after the amount in one message.
check("an amount with the coin after it keeps its words and loses the space before the stop",
      sf._icon_amounts("Received 500  Fight Money .") == "Received 500 Fight Money.",
      repr(sf._icon_amounts("Received 500  Fight Money .")))
check("the coin before an amount moves after it, and the game's own FM is not said twice",
      sf._icon_amounts("Reward:  Fight Money 500FM") == "Reward: 500 Fight Money",
      repr(sf._icon_amounts("Reward:  Fight Money 500FM")))
check("both names for the coin have words", set(sf.ICON_WORDS) >= {"icon_FM", "fm"})


# CFN's entries are pictures: nothing on the screen names them, and only the
# description line changes as the cursor moves. The game's own text holds the
# name just above the description it belongs to.
def cfn_menu(description):
    return [item("Konggster", 1379, 53), item("Fight Request OFF", 845, 947), item(description, 110, 992)]


BLACKLIST = "View and manage blacklisted players. You can blacklist players via the Fighter Profile."
RANKING = "View League Point rankings."
check("a description names its entry from the game's own text",
      sf.entry_title(BLACKLIST) == "Blacklist" and sf.entry_title(RANKING) == "Ranking",
      repr((sf.entry_title(BLACKLIST), sf.entry_title(RANKING))))
check("moving in CFN says the entry, then what it does",
      sf.landed_on(cfn_menu(RANKING), cfn_menu(BLACKLIST)) == ["Blacklist", BLACKLIST],
      repr(sf.landed_on(cfn_menu(RANKING), cfn_menu(BLACKLIST))))
check("a description the game pairs with nothing is said alone",
      sf.entry_title("Something the game never wrote.") is None
      and sf.landed_on(cfn_menu("A."), cfn_menu("Something the game never wrote.")) ==
      ["Something the game never wrote."])
check("what a setting is set to is never taken for an entry's name",
      not any(t.lower() in sf.TITLE_NEVER for t in sf._title_index().values() if t))


# CFN's move is the description line alone, so it is said at once rather than
# after the settling a move with parts arriving a frame apart needs.
at_once = narrate([(0.0, cfn_menu(RANKING)), (0.3, cfn_menu(RANKING)), (0.4, cfn_menu(BLACKLIST))])
check("a move that is only the description is said the moment it is read",
      [(t, s) for t, s in at_once][-1] == (0.4, "Blacklist. " + BLACKLIST), repr(at_once))
# The main menu's icon row moves with its banner and its description, which is
# what settling is for: the banner can arrive a frame after the description.
slower = narrate([(0.0, on_exit), (0.3, on_exit), (0.4, on_login), (0.5, on_login), (0.7, on_login)])
check("a move with more than the description still settles before it is said",
      [(t, s) for t, s in slower][-1] == (0.7, "LOGIN"), repr(slower))


# A Fighter Profile's KO'd Ratio page, as read live on 2026-09-22: the
# match-up on two rows, the one the cursor is on drawn black and the other
# white, and beside them in the same panel the chart's title and a column of
# labels, each with its figure under it.
BLACK = (0.0, 0.0, 0.0, 1.0)


def profile_matchup(fighter="ZEKU", opponent="All Characters", cursor=0, figure="0"):
    mem = FakeMemory(size=0x21000)
    root = display_object(mem, 0, 0, 0, WHITE)
    panel = display_object(mem, root, 0, 0, WHITE)
    picker = display_object(mem, panel, 636, 348, WHITE)
    for n, name in enumerate((fighter, opponent)):
        row = display_object(mem, picker, 204, 6 + 49 * n, WHITE)
        holder = display_object(mem, row, 15, 5, BLACK if n == cursor else WHITE)
        text_field(mem, holder, 0, 0, [name])
    text_field(mem, display_object(mem, panel, 780, 651, WHITE), 0, 0, ["ROUND K.O."])
    for n, label in enumerate(("Normal Attack", "Unique Attack", "Other")):
        stat = display_object(mem, panel, 1112, 455 + 60 * n, WHITE)
        text_field(mem, stat, 0, 0, [label])
        text_field(mem, stat, 0, 20, [figure])
    return sf.ScaleformText(mem, MODULE).items()


def picked(items):
    return [it.text for it in items if it.selected]


check("the match-up row drawn black is the one the cursor is on",
      picked(profile_matchup()) == ["ZEKU"] and picked(profile_matchup(cursor=1)) == ["All Characters"],
      repr((picked(profile_matchup()), picked(profile_matchup(cursor=1)))))
check("with neither row black, as while the list beside has the cursor, nothing is",
      picked(profile_matchup(cursor=None)) == [], repr(picked(profile_matchup(cursor=None))))
check("changing the fighter says the new one alone",
      sf.landed_on(profile_matchup(), profile_matchup("SAKURA")) == ["SAKURA"],
      repr(sf.landed_on(profile_matchup(), profile_matchup("SAKURA"))))
check("going down to the opponent's row says it, and changing it the new one",
      sf.landed_on(profile_matchup(), profile_matchup(cursor=1)) == ["All Characters"]
      and sf.landed_on(profile_matchup(cursor=1), profile_matchup(opponent="RYU", cursor=1)) == ["RYU"],
      repr(sf.landed_on(profile_matchup(), profile_matchup(cursor=1))))
check("the read key says the match-up, then each figure after its label",
      sf.matchup_details(profile_matchup(opponent="RYU", cursor=1)) ==
      ["ZEKU versus RYU", "ROUND K.O.", "Normal Attack 0", "Unique Attack 0", "Other 0"],
      repr(sf.matchup_details(profile_matchup(opponent="RYU", cursor=1))))
check("a figure still loading, or missing, is no data",
      sf.matchup_details(profile_matchup(figure="---"))[2] == "Normal Attack no data",
      repr(sf.matchup_details(profile_matchup(figure="---"))))
check("no match-up elsewhere, or while the cursor is on the list beside it",
      sf.matchup_details(on_story) == [] and sf.matchup_details(profile_matchup(cursor=None)) == [])


# Win Ratio by Character: each fighter's row holds the name a layer deeper and
# with a part more than "WINS: ", "MATCH: " and their figures beside it, the
# shape of a prompt's chosen answer, and every name was said (2026-09-22).
def stats_row(name, beside):
    mem = FakeMemory(size=0x21000)
    root = display_object(mem, 0, 0, 0, WHITE)
    row = display_object(mem, root, 600, 350, WHITE)
    holder = display_object(mem, row, 43, 26, WHITE, children=3)
    text_field(mem, display_object(mem, holder, 0, 0, WHITE), 0, 0, [name])
    for n, text in enumerate(beside):
        text_field(mem, display_object(mem, row, 278 + 222 * (n % 2), 24 * (n // 2), WHITE, children=2),
                   0, 0, [text])
    return sf.ScaleformText(mem, MODULE).items()


check("a fighter beside their figures is not a prompt's answer",
      picked(stats_row("RYU", ["WINS: ", "MATCH: ", "42.86%", "378"])) == [],
      repr(picked(stats_row("RYU", ["WINS: ", "MATCH: ", "42.86%", "378"]))))
check("built the same way beside words, it still is",
      picked(stats_row("Yes", ["No"])) == ["Yes"], repr(picked(stats_row("Yes", ["No"]))))
check("nor beside a level and its experience, as on Character Level",
      picked(stats_row("RYU", ["Lv. 20", "EXP 1781/3700"])) == []
      and picked(stats_row("RYU", ["Lv. ---", "EXP ---/---"])) == [],
      repr(picked(stats_row("RYU", ["Lv. ---", "EXP ---/---"]))))


# A Fighter Profile's list of pages: entries under a heading have three parts,
# entries that are headings themselves four, and the highlight bar, the second
# part, shows on the cursor's row alone. The cursor on "Fight Money Earned", a
# four-part row, was never found (2026-09-23).
def profile_pages(cursor, widths=(1, 4, 3, 3, 4, 3, 4)):
    tree = {}
    def node(obj, kids=(), flags=1):
        tree[obj] = {"kids": list(kids), "cx": (1, 1, 1, 1), "flags": flags}
    rows = []
    for i, width in enumerate(widths):
        row = 3000 + i * 10
        parts = [row + p for p in range(1, width + 1)]
        for p, part in enumerate(parts):
            node(part, flags=0 if p == 1 and i != cursor else 1)
        node(row, parts)
        rows.append(row)
    node(2999, rows)
    return (lambda o: tree.get(o, {}).get("kids", []),
            lambda o: (tree[o]["cx"], tree[o]["flags"]) if o in tree else None, rows)


pkids, plook, prows = profile_pages(cursor=6)
check("the usual-size rows alone cannot find the cursor on a heading entry",
      sf.highlighted_row(pkids, plook, sf.grid_tiles(pkids, 2999, minimum=2)) is None)
check("comparing the parts every row has finds it",
      sf.highlighted_mixed_row(pkids, plook, 2999) == prows[6])
qkids, qlook, qrows = profile_pages(cursor=3)
check("and a cursor on an ordinary entry the same way",
      sf.highlighted_mixed_row(qkids, qlook, 2999) == qrows[3])
def profile_page(figures, entry="Overall (Cumulative)"):
    """A Fighter Profile page as logged on 2026-09-23: the list of pages on the
    left, the player's panel and the page's figures in one panel on the right."""
    movie, common, right, player, pages, tab = 900, 901, 902, 903, 904, 905
    out = [sf.TextItem("Steam ID:76561198173997646", 643, 160, WHITE, 5, chain=(910, player, right, common, movie)),
           sf.TextItem("Player Level", 649, 243, WHITE, 5, chain=(911, player, right, common, movie)),
           sf.TextItem("Discipline", 319, 165, WHITE, 4, chain=(912, tab, common, movie)),
           sf.TextItem(entry, 320, 321, WHITE, 5, chain=(913, 914, pages, common, movie), chosen=True)]
    out += [sf.TextItem(text, x, y, WHITE, 5, chain=(920 + i, 960 + i // 2, right, common, movie))
            for i, (text, x, y) in enumerate(figures)]
    return out


win_ratio = profile_page([("TOTAL MATCHES: ", 958.6, 391.1), ("12426", 959.6, 412.1),
                          ("STRAIGHT WINS: ", 1122.7, 564.0), ("2957", 1122.7, 585.0),
                          ("WIN RATE", 780.6, 596.0), ("49.39%", 780.6, 628.0),
                          ("WINS: ", 1122.7, 632.0), ("3180", 1122.7, 653.0),
                          ("LOSSES:", 1122.8, 700.0), ("6289", 1122.8, 721.0)])
check("a profile page's figures are read with their labels, top to bottom",
      sf.profile_page_details(win_ratio) == ["Overall (Cumulative)", "TOTAL MATCHES: 12426", "STRAIGHT WINS: 2957",
                                             "WIN RATE 49.39%", "WINS: 3180", "LOSSES: 6289"],
      repr(sf.profile_page_details(win_ratio)))
by_character = profile_page([("WINS: ", 878.6, 350.1), ("MATCH: ", 1100.7, 350.1), ("42.86%", 878.6, 374.1),
                             ("378", 1100.7, 374.1), ("RYU", 643.6, 376.1),
                             ("WINS: ", 878.6, 416.1), ("MATCH: ", 1100.7, 416.1), ("0.00%", 878.6, 440.1),
                             ("0", 1100.7, 440.1), ("KEN", 643.6, 442.1)], entry="Overall (Cumulative)")
check("a table's rows are read left to right, the fighter first",
      sf.profile_page_details(by_character)[1:] == ["RYU", "WINS: 42.86%", "MATCH: 378",
                                                    "KEN", "WINS: 0.00%", "MATCH: 0"],
      repr(sf.profile_page_details(by_character)))
check("nothing of it off the profile", sf.profile_page_details(on_story) == [])


# Moving through Character Level's rows, each lit by its highlight bar: the
# experience drawn highest, the level below it, the name lowest and leftmost.
def level_row(name, level, exp, row, y):
    return [sf.TextItem(f"EXP {exp}", 961.6, y - 23, WHITE, 9, chosen=True, row=row),
            sf.TextItem(f"Lv. {level}", 860.6, y - 10, WHITE, 9, chosen=True, row=row),
            sf.TextItem(name, 643.6, y, WHITE, 9, chosen=True, row=row)]


page_entry = [sf.TextItem("Character Level", 319.6, 355.3, WHITE, 9, chosen=True, row=77)]
on_ryu = page_entry + level_row("RYU", 20, "1781/3700", 81, 376)
on_ken = page_entry + level_row("KEN", 12, "750/1600", 82, 442)
check("a table's row is said as drawn, the fighter first",
      sf.landed_on(on_ryu, on_ken) == ["KEN", "Lv. 12", "EXP 750/1600"], repr(sf.landed_on(on_ryu, on_ken)))
check("and the read key says it the same way",
      mn.selection_phrase(on_ken) == "Character Level. KEN. Lv. 12. EXP 750/1600", repr(mn.selection_phrase(on_ken)))
# CFN's timeline, as read live on 2026-09-23: every entry has a frame and a
# background switched on, wholly transparent but on the cursor's entry.
def timeline_rows(cursor, count=6):
    tree = {}
    def node(obj, kids=(), alpha=1.0):
        tree[obj] = {"kids": list(kids), "cx": (1, 1, 1, alpha), "flags": 1}
    rows = []
    for i in range(count):
        row = 5000 + i * 10
        parts = [row + p for p in range(1, 8)]
        for p, part in enumerate(parts):
            node(part, alpha=1.0 if p > 1 or i == cursor else 0.0)
        node(row, parts)
        rows.append(row)
    return (lambda o: tree.get(o, {}).get("kids", []),
            lambda o: (tree[o]["cx"], tree[o]["flags"]) if o in tree else None, rows)


tkids, tlook, trows = timeline_rows(cursor=3)
check("a part switched on but wholly transparent counts as off",
      sf.highlighted_row(tkids, tlook, trows) == trows[3])
entry_lit = [sf.TextItem("Sep 22, 2026, 9:38:13 PM", 1668, 240, WHITE, 7, chosen=True, row=91),
             sf.TextItem("jamestoh", 1668, 264, WHITE, 7, chosen=True, row=91),
             sf.TextItem("Is online!", 1668, 288, WHITE, 7, chosen=True, row=91)]
next_lit = [sf.TextItem("Sep 17, 2026, 7:14:31 AM", 1668, 316, WHITE, 7, chosen=True, row=92),
            sf.TextItem("jamestoh", 1668, 340, WHITE, 7, chosen=True, row=92),
            sf.TextItem("Lost to Ryosei0308... [Rank Match 1-2]", 1668, 364, WHITE, 7, chosen=True, row=92)]
check("a timeline entry is who and what, and when for the read key",
      sf.timeline_entry(next_lit)[:3] == ("Sep 17, 2026, 7:14:31 AM", "jamestoh. Lost to Ryosei0308... [Rank Match 1-2]",
                                          "September 17, 2026, 7:14 AM"), repr(sf.timeline_entry(next_lit)))
moving_timeline = narrate([(0.0, entry_lit), (0.05, entry_lit), (0.5, next_lit), (0.55, next_lit)])
check("moving through the timeline says who and what, not when, once the entry holds",
      moving_timeline == [(0.05, "jamestoh. Is online!"), (0.55, "jamestoh. Lost to Ryosei0308... [Rank Match 1-2]")],
      repr(moving_timeline))


def timeline_at(date, who, what):
    """The cursor's entry: the list scrolls under it, so its place stays put."""
    return [sf.TextItem(date, 1668, 240, WHITE, 7, chosen=True, row=93),
            sf.TextItem(who, 1668, 264, WHITE, 7, chosen=True, row=93),
            sf.TextItem(what, 1668, 288, WHITE, 7, chosen=True, row=93)]


BATTLE = "Started [Battle Lounge] Battle with Konggster"
FRIENDS = "And you are now CFN friends!"
same_player = narrate([(0.0, timeline_at("Sep 16, 2026, 1:02:19 AM", "jamestoh", "Is online!")),
                       (0.05, timeline_at("Sep 16, 2026, 1:02:19 AM", "jamestoh", "Is online!")),
                       (0.5, timeline_at("Sep 16, 2026, 1:01:19 AM", "jamestoh", BATTLE)),
                       (0.55, timeline_at("Sep 16, 2026, 1:01:19 AM", "jamestoh", BATTLE)),
                       (1.0, timeline_at("Sep 16, 2026, 12:57:05 AM", "jamestoh", BATTLE)),
                       (1.05, timeline_at("Sep 16, 2026, 12:57:05 AM", "jamestoh", BATTLE)),
                       (1.5, timeline_at("Sep 15, 2026, 9:00:00 PM", "Take-A-Nappa", BATTLE)),
                       (1.55, timeline_at("Sep 15, 2026, 9:00:00 PM", "Take-A-Nappa", BATTLE))])
check("each entry is said whole: the same player, the same event, even only another date",
      [s for _, s in same_player] == ["jamestoh. Is online!", f"jamestoh. {BATTLE}", f"jamestoh. {BATTLE}",
                                      f"Take-A-Nappa. {BATTLE}"], repr(same_player))
half_way = narrate([(0.0, timeline_at("Sep 16, 2026, 1:02:19 AM", "N0tso55", FRIENDS)),
                    (0.05, timeline_at("Sep 16, 2026, 1:02:19 AM", "N0tso55", FRIENDS)),
                    (0.5, timeline_at("Sep 15, 2026, 8:00:00 PM", "N0tso55", FRIENDS)),
                    (0.55, timeline_at("Sep 15, 2026, 8:00:00 PM", "bettyd0ts", FRIENDS)),
                    (0.6, timeline_at("Sep 15, 2026, 8:00:00 PM", "bettyd0ts", FRIENDS))])
check("an entry caught half way through changing is not said",
      [s for _, s in half_way] == [f"N0tso55. {FRIENDS}", f"bettyd0ts. {FRIENDS}"], repr(half_way))
stacked = [sf.TextItem("SCREW PILE DRIVER", 448, 290, WHITE, 9, chosen=True, row=90),
           sf.TextItem("full circle plus punch", 447, 333, WHITE, 9, chosen=True, row=90)]
check("a move's name over its command stays first, a pixel further across or not",
      [it.text for it in sf.left_to_right_rows(stacked)] == ["SCREW PILE DRIVER", "full circle plus punch"])

# A fighter's row on Character Level, as read live on 2026-09-23: six parts of
# different kinds (name, level, experience bar), one of them shown alone, which
# the rule for mixed lists took for a highlighted row in every fighter's row.
def fighter_row():
    tree = {}
    def node(obj, kids=(), flags=1):
        tree[obj] = {"kids": list(kids), "cx": (1, 1, 1, 1), "flags": flags}
    parts, next_id = [], [4000]
    for kinds, shown_first in (([0, 1], 1), ([0, 3], 0), ([2, 2, 2], 0), ([0, 4], 0), ([0, 1], 0), ([0, 1], 0)):
        part = next_id[0]; next_id[0] += 100
        inner = []
        for j, n in enumerate(kinds):
            obj = part + 1 + j * 10
            node(obj, [obj + 1 + k for k in range(n)], flags=1 if (j or shown_first) else 0)
            for k in range(n):
                node(obj + 1 + k)
            inner.append(obj)
        node(part, inner)
        parts.append(part)
    node(3999, parts)
    return (lambda o: tree.get(o, {}).get("kids", []),
            lambda o: (tree[o]["cx"], tree[o]["flags"]) if o in tree else None)


fkids, flook = fighter_row()
check("a fighter's row of different parts is not a list whose cursor it holds",
      sf.highlighted_mixed_row(fkids, flook, 3999) is None)
check("a list of rows all one size is left to the usual rule",
      sf.highlighted_mixed_row(*profile_pages(cursor=2, widths=(3, 3, 3, 3, 3))[:2], 2999) is None)


# The main menu's banner keeps the cursor's mark as it names the icon you are
# on, then rotates through adverts every five seconds with the description line
# unchanged. Each advert was said as a move while the user sat on Gallery
# (2026-09-22).
def banner_menu(banner, description, date=None, on=None):
    entries = (("ARCADE", 442, 219), ("STORY", 442, 339), ("VERSUS", 442, 459), ("CHALLENGES", 442, 579),
               ("TRAINING", 442, 699), ("BATTLE SETTINGS", 442, 819), ("CFN", 909, 586), ("SHOP", 922, 819))
    # The mode the cursor is on is drawn in the banner, not in its place.
    out = [item(t, x, y, GREY) for t, x, y in entries if t != on]
    shown = [item(banner, 799, 452)] + ([item(date, 799, 191)] if date else [])
    for it in shown:
        it.chosen = True
    return out + shown + [item(description, 110, 992)]


GALLERY_LINE = "View the illustrations and songs that have been unlocked in other modes here."
LOGIN_LINE = "Log into server. You can use network functions by logging in."
adverts = narrate([
    (0.0, banner_menu("GALLERY", GALLERY_LINE)),
    (30.0, banner_menu("Nostalgia Collection", GALLERY_LINE)),
    (35.0, banner_menu("Fighting Chance", GALLERY_LINE, date="Aug 31, 2026 - Sep 30, 2026")),
    (40.0, banner_menu("UPGRADE KIT AVAILABLE NOW", GALLERY_LINE)),
    (41.0, banner_menu("LOGIN", LOGIN_LINE)),
])
check("the banner's adverts are not moves, and a move beside them still is",
      adverts == [(0.0, "GALLERY"), (41.0, "LOGIN")], repr(adverts))
late = narrate([(0.0, banner_menu("GALLERY", GALLERY_LINE)), (5.0, banner_menu("GALLERY", LOGIN_LINE)),
                (5.3, banner_menu("LOGIN", LOGIN_LINE))])
SETTINGS_LINE = "You can change your Title, controller settings, and the default cursor position."
on_mode = narrate([
    (0.0, banner_menu("BATTLE SETTINGS", SETTINGS_LINE, on="BATTLE SETTINGS")),
    (30.0, banner_menu("UPGRADE KIT AVAILABLE NOW", SETTINGS_LINE, on="BATTLE SETTINGS")),
    (35.0, banner_menu("Nostalgia Collection", SETTINGS_LINE, on="BATTLE SETTINGS")),
])
check("the adverts are not moves with the cursor on a mode, whose name leaves the list",
      on_mode == [(0.0, "BATTLE SETTINGS")], repr(on_mode))
SHOP_LINE = "Go to the purchase screen for content displayed in the Information section."
MODE_LINE = "Begin the game mode displayed in the Information section."
on_banner = narrate([
    (0.0, [item("Fighting Chance", 157, 507, GOLD), item("Choose a category.", 110, 992)]),
    (1.0, banner_menu("UPGRADE KIT AVAILABLE NOW", SHOP_LINE)),
    (6.0, banner_menu("Nostalgia Collection", MODE_LINE)),
    (11.0, banner_menu("Fighting Chance", SHOP_LINE, date="Aug 31, 2026 - Sep 30, 2026")),
    (12.0, banner_menu("ARCADE", "A single player mode.", on="ARCADE")),
])
check("on the banner itself, the advert arrived on is said and the rest are not",
      [s for _, s in on_banner][1:] == ["UPGRADE KIT AVAILABLE NOW", "ARCADE"], repr(on_banner))
check("the banner catching up with the description a moment late is still said",
      late[-1:] == [(5.3, "LOGIN")], repr(late))
check("no banner off the main menu", sf.banner_texts(profile_matchup()) == set())


# The same screen in memory. Moving, the outline and the name under the grid
# change a read apart, and a stage was said with its neighbour's tick: "The
# Grid. Not ticked", "Dojo. Ticked" (2026-09-23). A stage is named once they
# have agreed for two reads running.
def set_flags(mem, obj, flags):
    data = mem.ptr(mem.ptr(obj + sf.DISPLAY_RENDER_NODE) + sf.RENDER_NODE_DATA)
    mem.put(data + NODE_FLAG_WORD, "<H", flags)


def set_text(mem, docview, text):
    styled = mem.ptr(docview + sf.DOCVIEW_TEXT)
    para = mem.ptr(mem.ptr(styled + sf.TEXT_PARAGRAPHS))
    chars = mem.ptr(para)
    encoded = (text + "\0").encode("utf-16-le")
    mem.buf[chars - HEAP : chars - HEAP + len(encoded)] = encoded
    mem.put(para + 8, "<QQ", len(text) + 1, len(text) + 1)


def random_stage_memory():
    mem = FakeMemory(size=0x41000)
    root = display_object(mem, 0, 0, 0, WHITE)
    popup = display_object(mem, root, 1018, 222, WHITE)
    holder = display_object(mem, popup, 0, 0, WHITE)
    grid = display_object(mem, holder, 22, 80, WHITE)
    tiles, outlines = [], []
    for i in range(6):
        tile = display_object(mem, grid, 220 * (i % 3), 52 * (i // 3), WHITE)
        outline = display_object(mem, tile, 0, 0, WHITE, flags=1 if i == 0 else 0)
        parts = [outline, display_object(mem, tile, 0, 0, WHITE),
                 display_object(mem, tile, 0, 0, (0.4, 0.4, 0.4, 1.0) if i == 1 else WHITE),   # Dojo, left out
                 display_object(mem, tile, 156, 0, WHITE)]
        badge = display_object(mem, tile, 173, 7, WHITE)
        set_children(mem, badge, [display_object(mem, badge, 0, 0, WHITE, flags=0)])
        parts += [badge, display_object(mem, tile, 156, 20, WHITE)]
        set_children(mem, tile, parts)
        tiles.append(tile)
        outlines.append(outline)
    set_children(mem, grid, tiles)
    set_children(mem, holder, [grid])
    # The name nearer the grid than the tab, as in the game (five levels
    # against seven there, three against four here).
    text_field(mem, display_object(mem, popup, 178, 15, WHITE), 0, 0, ["ALL   "])
    name = text_field(mem, popup, 40, 589, ["The Grid"])
    set_children(mem, popup, [holder])
    foot_outer = display_object(mem, root, 0, 0, WHITE)
    foot_inner = display_object(mem, foot_outer, 0, 0, WHITE)
    set_children(mem, foot_outer, [foot_inner])
    text_field(mem, foot_inner, 110, 992, [sf.RANDOM_STAGE_LINE])
    set_children(mem, root, [popup, foot_outer])
    return mem, outlines, name


smem, outlines, stage_name = random_stage_memory()
sreader = sf.ScaleformText(smem, MODULE)
first, steady = sreader.items(), sreader.items()   # the first read finds the grid itself
check("a stage is not named on the first read of its grid, only once it holds",
      picked(first) == [] and picked(steady) == ["ALL   ", "The Grid"]
      and [it.ticked for it in steady if it.text == "The Grid"] == [True],
      repr((picked(first), picked(steady))))
set_flags(smem, outlines[0], 0)
set_flags(smem, outlines[1], 1)
outline_moved = sreader.items()
set_text(smem, stage_name, "Dojo")
name_moved, settled = sreader.items(), sreader.items()
check("while the outline and the name disagree the stage is not named, and the tab stays",
      picked(outline_moved) == ["ALL   "] and picked(name_moved) == ["ALL   "]
      and picked(settled) == ["ALL   ", "Dojo"] and [it.ticked for it in settled if it.text == "Dojo"] == [False],
      repr((picked(outline_moved), picked(name_moved), picked(settled))))
moved_said = narrate([(0.0, steady), (0.1, outline_moved), (0.2, name_moved), (0.3, settled)])
check("so the move says the stage once, with its own tick",
      moved_said == [(0.0, "ALL. The Grid. Ticked"), (0.3, "Dojo. Not ticked")], repr(moved_said))


# A replay's controls, as read live on 2026-09-23: the left trigger before
# "Previous Scene", both bumpers side by side before "Change Playback Speed",
# Y before "Pause", shown for five seconds as playback starts or resumes.
rmem = FakeMemory()
rroot = display_object(rmem, 0, 0, 0, WHITE)
picture_field(rmem, rroot, 510, 902, [("picture", "button_lt"), ("text", " Previous Scene   "),
                                      ("picture", "button_lb"), ("picture", "button_rb"),
                                      ("text", " Change Playback Speed   "), ("picture", "button_y"), ("text", " Pause")])
replay_items = sf.ScaleformText(rmem, MODULE).items()
controls_line = next((it for it in replay_items if "Playback" in it.text), None)
check("a hint's buttons are kept with the words after each",
      controls_line is not None and controls_line.buttons ==
      ((10, "Previous Scene"), (8, ""), (9, "Change Playback Speed"), (5, "Pause")),
      repr(controls_line.buttons if controls_line else None))
real_style = sf.buttons.style
try:
    sf.buttons.style = lambda: "playstation"
    playstation = sf.replay_controls(replay_items)
    appearing = narrate([(0.0, []), (1.0, replay_items), (1.5, replay_items)])
    # Mid-replay: nothing selected before or after, only the line coming and going.
    hud = [sf.TextItem("Ver. 07.002", 960, 174, (1, 1, 1, 0.8), 4, chain=(1, 2))]
    mid_replay = narrate([(0.0, hud), (0.5, hud), (1.0, hud + replay_items), (1.5, hud + replay_items),
                          (6.0, hud), (9.0, hud + replay_items), (14.0, hud),
                          (20.0, on_story), (30.0, hud), (31.0, hud + replay_items)])
    sf.buttons.style = lambda: "xbox"
    xbox = sf.replay_controls(replay_items)
finally:
    sf.buttons.style = real_style
check("as the controls appear, the buttons are said with them",
      [s for _, s in appearing] == ["L2, Previous Scene. L1 or R1, Change Playback Speed. triangle, Pause"],
      repr(appearing))
check("the controls are said once a replay, as they first appear, though nothing is selected",
      [t for t, s in mid_replay if "Playback" in s] == [1.0, 31.0], repr(mid_replay))
check("a replay's controls name each button in the chosen style, side by side as either",
      playstation and playstation[1] == "L2, Previous Scene. L1 or R1, Change Playback Speed. triangle, Pause"
      and xbox[1] == "left trigger, Previous Scene. left bumper or right bumper, Change Playback Speed. Y, Pause",
      repr((playstation, xbox)))
check("the line as it is drawn is what a move would have said",
      playstation and playstation[0] == "Previous Scene Change Playback Speed Pause", repr(playstation))
check("no replay controls elsewhere", sf.replay_controls(on_story) is None)
version = sf.TextItem("Ver. 07.002", 960, 174, (1, 1, 1, 0.8), 4, chain=(1, 2))
kept = mn.Narrator()
kept.step(replay_items + [version], 0.0)
kept.step([version], 6.0)
still = kept.replay_controls
kept.step(on_story, 7.0)
check("the controls are kept while the replay lasts and let go after it",
      still is not None and "Change Playback Speed" in still and kept.replay_controls is None
      and sf.in_replay([version]) and not sf.in_replay(on_story), repr((still, kept.replay_controls)))

# Numbers whose meaning is a picture beside them are named by the element
# holding them: the header's Fight Money total, read from the game's names.
mem = FakeMemory()
root = display_object(mem, 0, 0, 0, WHITE, name="menuRoot")
header = display_object(mem, root, 0, 0, WHITE, name="__id0_")
text_field(mem, display_object(mem, header, 1731, 65, WHITE, name="moneyLabelElement"), 0, 0, ["128690"])
text_field(mem, display_object(mem, header, 1387, 84, WHITE, name="lPLabelElement"), 0, 0, ["6178 LP"])
text_field(mem, display_object(mem, header, 600, 400, WHITE, name="scoreLabel"), 0, 0, ["20320"])
named = sf.ScaleformText(mem, MODULE)
read = {it.text: it for it in named.items()}
check("the header's Fight Money total says what it is",
      "128690 Fight Money" in read and read["128690 Fight Money"].part == "moneyLabelElement", repr(sorted(read)))
check("other numbers are left as they are", "20320" in read and "6178 LP" in read, repr(sorted(read)))
check("an object's instance name is read through its handle",
      named.object_name(read["6178 LP"].chain[1]) == "lPLabelElement"
      and named.object_name(read["6178 LP"].chain[0]) is None)

# Challenges' Missions page: each mission a row of named parts, the cursor's
# row lit, as read live on 2026-10-04.
def mission(row, y, title, progress, deadline, left, reward, lit):
    parts = [(title, "target_title", 516, 0), (progress, "progress", 1470, 42),
             ("START", "start_date_title", 591, 43), ("Oct 1, 2026, 10:00:00 PM", "start_date", 751, 43),
             ("DEADLINE", "end_date_title", 591, 68), (deadline, "end_date", 751, 68),
             (left, "remain_date", 1014, 68), ("Reward", "reward_title", 591, 93), (reward, "reward", 751, 93)]
    out = [sf.TextItem(text, x, y + dy, WHITE, 5, chain=(row * 10 + i, row * 10 + 5 + i, row, 2, 1),
                       chosen=lit, row=row if lit else 0, part=part)
           for i, (text, part, x, dy) in enumerate(parts)]
    sf.name_amounts(out)
    return out


def missions_page(lit, left=" 4:03 remaining"):
    tabs = [sf.TextItem(t, 157, y, GOLD if t == "Missions" else GREY, 4, chain=(500 + y, 600, 3, 1),
                        part="labelElement") for t, y in (("Trials", 199), ("Missions", 287))]
    return tabs + (mission(100, 158, " Perform a normal throw 10 time(s)!", "0/10", "Oct 4, 2026, 9:00:00 PM",
                           f"({left})", "50", lit == 1)
                   + mission(200, 310, " Win 1 Battle Lounge match(es)!", "0/1", "Oct 8, 2026, 9:00:00 PM",
                             "(Days left: 4)", "500", lit == 2))


check("a mission's reward is Fight Money", any(it.text == "50 Fight Money" for it in missions_page(1)))
check("a mission in brief: what to do, progress, reward, time left",
      mn.phrase(sf.mission_entry(missions_page(1))) ==
      "Perform a normal throw 10 times! Progress 0 of 10. Reward 50 Fight Money. 4 hours 3 minutes remaining",
      mn.phrase(sf.mission_entry(missions_page(1))))
check("a mission in full adds the deadline and when it started",
      mn.phrase(sf.mission_entry(missions_page(2), brief=False)) ==
      "Win 1 Battle Lounge match! Progress 0 of 1. Reward 500 Fight Money. 4 days left, deadline October 8, "
      "2026, 9:00 PM. Started October 1, 2026, 10:00 PM",
      mn.phrase(sf.mission_entry(missions_page(2), brief=False)))
check("a mission is no CFN timeline entry", sf.timeline_entry(missions_page(1)) is None)
check("nothing off the Missions page", sf.mission_entry(missions_page(0)) == [] and sf.mission_row(on_story) is None)
said = narrate([(0.0, missions_page(0)), (1.0, missions_page(1)), (2.0, missions_page(2)),
                (3.0, missions_page(2, left=" 4:02 remaining")), (4.0, missions_page(1, left=" 4:02 remaining"))])
check("each mission is said as the cursor reaches it, and not again as its clock ticks",
      [s for _, s in said] == [
          "Missions",
          "Perform a normal throw 10 times! Progress 0 of 10. Reward 50 Fight Money. 4 hours 3 minutes remaining",
          "Win 1 Battle Lounge match! Progress 0 of 1. Reward 500 Fight Money. 4 days left",
          "Perform a normal throw 10 times! Progress 0 of 10. Reward 50 Fight Money. 4 hours 2 minutes remaining"],
      repr(said))

# The shop's stage list as read live on 2026-10-04: nine parts a row, the
# price's backing shown only on the stage not owned, the cursor's bar only on
# the row the cursor is on.
SHOP_PARTS = ["backgroundElement", "moneyBackGround", "cursorElement", "isEntitlementElement",
              "goodsNameElement", "moneyImageElement", "moneyNameElement", "pointElement", "Newicon"]


def shop_list(cursor, unowned, named=True):
    tree, names = {}, {}
    rows = []
    for r in range(9):
        base = 1000 * (r + 1)
        parts = [base + p for p in range(len(SHOP_PARTS))]
        for p, part in enumerate(parts):
            shown = {"moneyBackGround": r == unowned, "cursorElement": r == cursor,
                     "isEntitlementElement": r != unowned, "moneyImageElement": r == unowned,
                     "moneyNameElement": r == unowned, "Newicon": False}.get(SHOP_PARTS[p], True)
            tree[part] = {"kids": [], "flags": 1 if shown else 0}
            names[part] = SHOP_PARTS[p]
        tree[base] = {"kids": parts, "flags": 1}
        rows.append(base)
    tree[50] = {"kids": rows, "flags": 1}
    kids = lambda o: tree.get(o, {}).get("kids", [])
    look = lambda o: ((1, 1, 1, 1), tree[o]["flags"]) if o in tree else None
    found = sf.highlighted_row(kids, look, sf.grid_tiles(kids, 50, minimum=sf.SHORT_LIST_ROWS),
                               names.get if named else None)
    return rows.index(found) if found in rows else None


check("the shop's cursor is its cursor bar, not the price shown on the one stage not owned",
      shop_list(cursor=0, unowned=2) == 0 and shop_list(cursor=2, unowned=2) == 2
      and shop_list(cursor=5, unowned=2) == 5)
check("without names the first part shown on one row decides, as before",
      shop_list(cursor=0, unowned=2, named=False) == 2)
price = [sf.TextItem("70000", 1334, 444, WHITE, 5, chain=(1, 2, 3, 4), part="moneyNameElement")]
sf.name_amounts(price)
check("a shop price is Fight Money", price[0].text == "70000 Fight Money", price[0].text)

# Trials' list of a fighter's trials, as logged on 2026-10-04: tiles 01 to 10,
# the panel's "#03" and the combo's steps, which come a read after the number.
def trial_list(lit, panel, steps):
    tiles = [sf.TextItem(f"{n:02d}", 500 + 202 * ((n - 1) % 2), 165 + 154 * ((n - 1) // 2),
                         GOLD if n == lit else GREY, 6, chain=(700 + n, 800 + n, 900 + n, 1000, 1001),
                         part="trialNo") for n in range(1, 11)]
    head = [sf.TextItem("RYU", 1190, 828, WHITE, 5, chain=(1100, 1101, 1200, 1001), part="character_name"),
            sf.TextItem(f"#{panel:02d}", 1620, 828, WHITE, 5, chain=(1110, 1111, 1200, 1001), part="trial")]
    rows = [sf.TextItem(text, 1019, 169 + 42 * i, WHITE, 8, chain=(1300 + i, 1400 + i, 1500 + i, 1600, 1700, 1200, 1001),
                        part="label") for i, text in enumerate(steps)]
    return tiles + head + rows


ryu_01 = ["Jumping Hard Punch", "JODAN SANRENGEKI"]
ryu_03 = ["Jumping Hard Punch", "Standing Medium Punch", "Crouching Medium Kick", "HADOKEN"]
check("a trial tile with its combo", sf.trial_preview(trial_list(1, 1, ryu_01)) ==
      ("01", "01. Jumping Hard Punch, JODAN SANRENGEKI"))
check("not while the panel shows another trial's", sf.trial_preview(trial_list(3, 1, ryu_01)) == ("03", None))
said = narrate([(0.0, trial_list(1, 1, ryu_01)), (1.0, trial_list(3, 3, [])), (1.1, trial_list(3, 3, ryu_03)),
                (2.0, trial_list(3, 3, ryu_03)), (3.0, trial_list(2, 2, [])), (4.0, trial_list(2, 2, []))])
check("each trial is said with its combo once it shows, the number alone if it never does",
      [s for _, s in said] == ["01. Jumping Hard Punch, JODAN SANRENGEKI",
                               "03. Jumping Hard Punch, Standing Medium Punch, Crouching Medium Kick, HADOKEN",
                               "02"], repr(said))

urien_07 = trial_list(7, 7, ["Crouching Light Punch", "CHARIOT TACKLE"])
for it in urien_07:
    if it.part == "trialNo" and it.text == "07":
        it.note = sf.TRIAL_NOT_CLEARED
check("a trial not yet cleared says so after its number",
      sf.trial_preview(urien_07) == ("07", "07. Not cleared. Crouching Light Punch, CHARIOT TACKLE"),
      repr(sf.trial_preview(urien_07)))
check("and its note is not said twice on a move",
      [s for _, s in narrate([(0.0, trial_list(1, 1, ryu_01)), (1.0, urien_07)])][1:]
      == ["07. Not cleared. Crouching Light Punch, CHARIOT TACKLE"])

# The Login icon says whether you are logged in, by the header's Fight Money
# total: a number logged in, "---" offline, as seen on 2026-10-04.
def header(money):
    out = [sf.TextItem(money, 1731.9, 65.2, WHITE, 6, chain=(1, 2, 3, 4), part="moneyLabelElement"),
           sf.TextItem("LOGIN", 799, 452, WHITE, 6, chain=(5, 6, 7, 4), chosen=True, part="labelElement")]
    sf.name_amounts(out)
    return out


check("logged in, the Login icon says so", sf.name_login(["LOGIN"], header("128690")) == ["Logged in"])
check("offline, it says you are not", sf.name_login(["LOGIN"], header("---")) == ["Login. Not logged in"]
      and header("---")[0].text == "Fight Money unavailable offline")
check("with no header to tell by, it is left as it is",
      sf.name_login(["LOGIN"], header("---")[1:]) == ["LOGIN"]
      and sf.name_login(["EXIT"], header("128690")) == ["EXIT"])

# Fighting Chance in the shop, as recorded on 2026-10-04: the purchase prompt,
# the cutscene's hint, and the prize, over the list whose row stays gold.
def shop_row(price):
    out = [sf.TextItem("[Dojo Fortune] Single Reading", 491, 524, GOLD, 7, chain=(3000, 3001, 3002, 3003, 3009),
                       part="goodsNameElement"),
           sf.TextItem(price, 1334, 528, GOLD, 7, chain=(3010, 3011, 3002, 3003, 3009), part="moneyNameElement")]
    return out


def purchase_prompt():
    rows = [("Price", "valueNameElement", 414, 603), ("100", "valueMoneyNameElement", 771, 606),
            ("Balance", "haveNameElement", 972, 603), ("129940", "haveMoneyNameElement", 1322, 606),
            ("Balance after purchase", "balanceNameElement", 893, 646),
            ("129840", "balanceMoneyNameElement", 1262, 650)]
    out = [sf.TextItem("Do you want to purchase this content?", 289, 286, WHITE, 5, chain=(3100, 3101, 3102, 3109),
                       part="labelElement")]
    out += [sf.TextItem(t, x, y, WHITE, 5, chain=(3110 + i, 3120 + i, 3103, 3109), part=part)
            for i, (t, part, x, y) in enumerate(rows)]
    out += [sf.TextItem("Purchase with Fight Money", 523, 702, GOLD, 7, chain=(3130, 3131, 3132, 3133, 3134, 3109),
                        part="labelElement"),
            sf.TextItem("Buy with Fortune Tickets", 1011, 702, WHITE, 7, chain=(3140, 3141, 3142, 3143, 3134, 3109),
                        part="labelElement")]
    return out


def prize():
    window = (3205, 3206, 3209)
    return [sf.TextItem("Items Obtained", 252, 101, WHITE, 8, chain=(3200, 3201, 3202, 3203) + window,
                        part="labelElement"),
            sf.TextItem("Ceremonial Salt", 748, 170, WHITE, 9, chain=(3210, 3211, 3212, 3213, 3214, 3203) + window,
                        part="goodsNameElement"),
            sf.TextItem("[Slots Used: 1 Max Owned: 5]\nThis ceremonial salt pile is said to bring good luck when "
                        "put on display.", 748, 219, WHITE, 9, chain=(3220, 3221, 3212, 3213, 3214, 3203) + window,
                        part="goodsInfoElement"),
            sf.TextItem("Ceremonial Salt", 531, 380, WHITE, 10, chain=(3230, 3231, 3232, 3233, 3234, 3235, 3203)
                        + window, part="goodsNameElement"),
            sf.TextItem("0%", 1235, 461, WHITE, 7, chain=(3240, 3241, 3242, 3203) + window, part="currentPoint"),
            sf.TextItem("+0%", 1336, 459, WHITE, 7, chain=(3250, 3241, 3242, 3203) + window, part="addPoint")]


def hint(text):
    return [sf.TextItem(f"  {text}", 1566, 980, WHITE, 5, chain=(3300, 3301, 3302, 3309), part="mText",
                        buttons=((0, text),))]


prompt = purchase_prompt()
sf.name_amounts(prompt)
check("the purchase prompt is its question, price and balances in Fight Money, then the button",
      sf.purchase_details(shop_row("100 Fight Money") + prompt) ==
      (["Do you want to purchase this content?", "Price 100 Fight Money", "Balance 129940 Fight Money",
        "Balance after purchase 129840 Fight Money"], "Purchase with Fight Money"),
      repr(sf.purchase_details(shop_row("100 Fight Money") + prompt)))
check("a reading's prize, its description and the Luck Gauge",
      sf.fortune_result(prize()) == "Items Obtained: Ceremonial Salt. Slots Used: 1 Max Owned: 5. This ceremonial "
      "salt pile is said to bring good luck when put on display. Luck Gauge 0%, +0%", repr(sf.fortune_result(prize())))
real_name = sf.buttons.name
sf.buttons.name = lambda number: "A"
try:
    said = narrate([(0.0, shop_row("100 Fight Money")), (1.0, shop_row("100 Fight Money") + prompt),
                    (2.0, shop_row("100 Fight Money")), (2.5, shop_row("100 Fight Money") + hint("Skip Cutscene")),
                    (5.0, shop_row("100 Fight Money") + hint("Next Screen")), (8.0, shop_row("100 Fight Money")),
                    (8.1, shop_row("500 Fight Money") + prize()), (9.2, shop_row("500 Fight Money") + prize()),
                    (12.0, shop_row("500 Fight Money"))])
finally:
    sf.buttons.name = real_name
check("a reading is said from its prompt to its prize, and the list's new price beneath is not",
      [x for _, x in said][1:] == [
          "Do you want to purchase this content? Price 100 Fight Money. Balance 129940 Fight Money. Balance after "
          "purchase 129840 Fight Money. Purchase with Fight Money",
          "A, Skip Cutscene", "A, Next Screen",
          "Items Obtained: Ceremonial Salt. Slots Used: 1 Max Owned: 5. This ceremonial salt pile is said to bring "
          "good luck when put on display. Luck Gauge 0%, +0%"], repr(said))

# With the tickets button chosen the prompt counts Fortune Tickets, not Fight
# Money: "Fortune Tickets 10", "Owned 15", "Amount Owned after Purchase 5".
tickets = purchase_prompt()
for it, text in zip(tickets[1:7], ["Fortune Tickets", "10", "Owned", "15", "Amount Owned after Purchase", "5"]):
    it.text = text
tickets[7].tint, tickets[8].tint = WHITE, GOLD
sf.name_amounts(tickets)
check("paying with tickets, the prompt's figures are tickets",
      sf.purchase_details(shop_row("4500 Fight Money") + tickets) ==
      (["Do you want to purchase this content?", "Fortune Tickets 10", "Owned 15", "Amount Owned after Purchase 5"],
       "Buy with Fortune Tickets"), repr(sf.purchase_details(shop_row("4500 Fight Money") + tickets)))


# Ten prizes: their list once, then each prize by name as the cursor moves,
# its description on the read key.
def ten_prizes(cursor):
    names = ["Color EX6 (Story): Nash", "Street Fighter IV Guile", "Super Street Fighter IV Abel"]
    window = (3405, 3406, 3409)
    out = [sf.TextItem("Items Obtained", 252, 101, WHITE, 8, chain=(3400, 3401, 3402, 3403) + window,
                       part="labelElement"),
           sf.TextItem(names[cursor], 748, 170, WHITE, 9, chain=(3410, 3411, 3412, 3413, 3414, 3403) + window,
                       part="goodsNameElement"),
           sf.TextItem(f"About {names[cursor]}.", 748, 219, WHITE, 9,
                       chain=(3420, 3421, 3412, 3413, 3414, 3403) + window, part="goodsInfoElement"),
           sf.TextItem("0%", 1235, 839, WHITE, 7, chain=(3440, 3441, 3442, 3403) + window, part="currentPoint")]
    out += [sf.TextItem(n, 531, 380 + 42 * i, WHITE, 10, chain=(3450 + i, 3460 + i, 3470 + i, 3480, 3481, 3482, 3403)
                        + window, part="goodsNameElement", chosen=i == cursor, row=3470 + i)
            for i, n in enumerate(names)]
    return shop_row("4500 Fight Money") + out


said = narrate([(0.0, shop_row("4500 Fight Money")), (1.0, ten_prizes(0)), (2.5, ten_prizes(0)),
                (3.0, ten_prizes(1)), (3.5, ten_prizes(2))])
check("ten prizes are listed once, then each said by name as the cursor reaches it",
      [x for _, x in said][1:] == ["Items Obtained: Color EX6 (Story): Nash, Street Fighter IV Guile, Super Street "
                                   "Fighter IV Abel. Luck Gauge 0%", "Street Fighter IV Guile",
                                   "Super Street Fighter IV Abel"], repr(said))
check("the read key gives the prize the cursor is on with its description",
      sf.fortune_detail(ten_prizes(1)) == "Street Fighter IV Guile. About Street Fighter IV Guile. Luck Gauge 0%",
      repr(sf.fortune_detail(ten_prizes(1))))

# CFN's Tournament tab, as read live on 2026-10-04: each row's parts named,
# the cursor's name gold; triangle opens the details panel over the list.
def tournament(row, y, name, lit, entered="4", full=True):
    texts = [(name, "tournamentNameLabelElement", 486, 0), ("Over", "tournamentStatusLabelElement", 1404, 0),
             ("Registration Period", "applicationPeriodLabelElement", 503, 41),
             ("Sep 27, 2026, 9:00 AM - Sep 29, 2026, 7:30 AM (Over)", "applicationPeriodDateTimeLabelElement", 696, 41),
             ("Max No. of Players", "entryMaxNum", 1465, 41), ("4", "entryMaxNumLabelElement", 1465, 43),
             ("Entered", "entryNum", 1465, 67), (entered, "entryNumLabelElement", 1465, 69),
             ("[Precondition]", "entryCondition", 532, 99), ("Hardware", "entryCondition1", 551, 119),
             ("No Preference", "entryConditionLabel1", 722, 119), ("[Rule Settings]", "ruleLabelElement", 1042, 99),
             ("R3/99sec/First To 1", "rule2LabelElement", 1062, 139)]
    if full:
        texts.append(("(Full)", "entryEndLabelElement", 1465, 93))
    gold = {"tournamentNameLabelElement", "entryMaxNum", "entryMaxNumLabelElement", "entryNum", "entryCondition",
            "entryCondition1", "entryConditionLabel1", "ruleLabelElement", "rule2LabelElement"}
    return [sf.TextItem(t, x, y + dy, GOLD if lit and part in gold else WHITE, 6,
                        chain=(row * 100 + i, row * 100 + 50 + i, row, 4900, 4999), part=part)
            for i, (t, part, x, dy) in enumerate(texts)]


def tournament_list(lit):
    return tournament(41, 243, "Kart96 CUP", lit == 1, entered="3", full=False) + tournament(42, 467, "garnetmiki CUP", lit == 2)


check("a tournament in brief: name, status, entries",
      mn.phrase(sf.tournament_entry(tournament_list(2))) == "garnetmiki CUP. Over. Entered 4 of 4. Full",
      mn.phrase(sf.tournament_entry(tournament_list(2))))
check("in full, its dates, conditions and rules",
      mn.phrase(sf.tournament_entry(tournament_list(1), brief=False)) ==
      "Kart96 CUP. Over. Entered 3 of 4. Registration Period: September 27, 2026, 9:00 AM - September 29, 2026, "
      "7:30 AM (Over). Precondition: Hardware No Preference. Rule Settings: R3/99sec/First To 1",
      mn.phrase(sf.tournament_entry(tournament_list(1), brief=False)))
check("moving between tournaments says each in brief",
      [x for _, x in narrate([(0.0, tournament_list(1)), (1.0, tournament_list(2))])] ==
      ["Kart96 CUP. Over. Entered 3 of 4", "garnetmiki CUP. Over. Entered 4 of 4. Full"])


def tournament_panel():
    window = (5003, 5004, 5009)
    head = [("garnetmiki CUP Details", "labelElement", 310, 163, (5100, 5101, 5102) + window),
            ("Tournament Name", "tournamentNameElement", 671, 242, (5110, 5111, 5120, 5121) + window),
            ("garnetmiki CUP", "tournamentNameLabelElement", 927, 242, (5112, 5113, 5120, 5121) + window),
            ("Host", "ownerElement", 671, 272, (5114, 5115, 5120, 5121) + window),
            ("garnetmiki", "ownerLabelElement", 927, 272, (5116, 5117, 5120, 5121) + window),
            ("[Precondition]", "longlabel", 360, 440, (5130, 5131, 5132, 5133, 5134, 5121) + window),
            ("Hardware", "labelLeft", 396, 472, (5140, 5141, 5142, 5133, 5134, 5121) + window),
            ("No Preference", "labelRight", 655, 472, (5143, 5144, 5142, 5133, 5134, 5121) + window),
            ("[Available Stages]", "longlabel", 360, 888, (5150, 5151, 5152, 5133, 5134, 5121) + window)]
    return [sf.TextItem(t, x, y, WHITE, len(chain), chain=chain, part=part) for t, part, x, y, chain in head]


check("the details panel is said as one passage, its empty last heading left out",
      sf.tournament_details(tournament_list(2) + tournament_panel()) ==
      "garnetmiki CUP Details. Host: garnetmiki. Precondition. Hardware: No Preference",
      repr(sf.tournament_details(tournament_list(2) + tournament_panel())))
check("and is no panel without its Host", sf.tournament_details(tournament_list(2)) is None)

# General Story's scenes, as read live on 2026-10-04: the number at x 507,
# a fight's name beside it or none, the side panel's "Act 1 Chapter 1 Scene 2".
def general_scene(number, name, place):
    out = [sf.TextItem("General Story", 157, 199, GOLD, 5, chain=(6000, 6001, 6002, 6009), part="labelElement"),
           sf.TextItem(number, 507, 309, GOLD, 6, chain=(6010, 6011, 6012, 6013, 6019), part="cutNumber",
                       note="Cleared on Normal"),
           sf.TextItem(place, 1194, 265, WHITE, 5, chain=(6020, 6021, 6022, 6029), part="cutNumber")]
    if name:
        out.append(sf.TextItem(name, 651, 377, GOLD, 6, chain=(6014, 6015, 6012, 6013, 6019), part="cutName"))
    return out


check("General Story's scenes are scenes, a scene with no name its number",
      sf.story_chapter(general_scene("2", "", "Act 1 Chapter 1 Scene 2")) == "Scene 2"
      and sf.story_chapter(general_scene("1", "NASH vs M. BISON", "Act 1 Chapter 1 Scene 1")) ==
      "Scene 1, NASH vs M. BISON")
check("and the read key adds its ribbons",
      sf.story_chapter(general_scene("2", "", "Act 1 Chapter 1 Scene 2"), with_note=True) ==
      "Scene 2. Cleared on Normal")
check("a chapter is still a chapter", sf.story_chapter(general_scene("2", "", "Act 1 Chapter 2")) == "Chapter 2")
check("ribbons in words", sf.story_clear_words({"clearIconEasy", "clearIconEx"}) == "Cleared on Normal and Extra"
      and sf.story_clear_words(set()) == "Not cleared"
      and sf.story_clear_words({"lockIcon", "clearIconEasy"}) == "Locked")

# The game's own subtitles, switched with square in a scene: its hint says
# "Hide Subtitles" while they show and "Show Subtitles" while hidden.
def scene_hint(word):
    return [sf.TextItem(f"  Skip   Select Scene   {word} Subtitles", 1222, 1012, WHITE, 4, chain=(7000, 7001, 7009))]


check("the game's subtitles are known by their hint",
      sf.game_subtitles(scene_hint("Hide")) is True and sf.game_subtitles(scene_hint("Show")) is False
      and sf.game_subtitles(scene_hint("Hide") + scene_hint("Show")) is None and sf.game_subtitles([]) is None)
switching = [(0.0, scene_hint("Hide")), (1.0, []), (2.0, scene_hint("Show")), (3.0, scene_hint("Hide"))]
watching = mn.Narrator(subtitles="on")
check("their switching is said while the mod's subtitles are on, not on first sight",
      [x for now, reading in switching if (x := watching.step(reading, now))]
      == ["Game subtitles off", "Game subtitles on"])
check("and not at all with them off", narrate(switching) == [])

# A story scene's controls, said once on starting each kind of story.
def general_hint(word="Hide"):
    return [sf.TextItem(f"  Skip   Select Scene   {word} Subtitles", 1222, 1012, WHITE, 4, chain=(7100, 7101, 7109),
                        buttons=((14, "Skip"), (8, "Select Scene"), (4, f"{word} Subtitles")))]


def character_hint():
    return [sf.TextItem("  Skip   History   Hide Subtitles   Next Line", 1222, 1012, WHITE, 4, chain=(7110, 7111, 7119),
                        buttons=((14, "Skip"), (9, "History"), (4, "Hide Subtitles"), (6, "Next Line")))]


real_name = sf.buttons.name
sf.buttons.name = {14: "Options", 8: "L1", 9: "R1", 4: "square", 6: "cross"}.get
try:
    check("a scene's controls in words", sf.story_scene_controls(general_hint()) ==
          (("Skip", "Select Scene"), "Options, Skip. L1, Select Scene. square, Hide Subtitles"))
    told = mn.Narrator()
    heard = [x for now, reading in [(0.0, general_hint()), (1.0, []), (2.0, general_hint("Show")), (3.0, []),
                                    (4.0, character_hint()), (5.0, []), (6.0, general_hint())]
             if (x := told.step(reading, now))]
    check("said once a kind of story, Character Story's after General Story's",
          heard == ["Scene controls. Options, Skip. L1, Select Scene. square, Hide Subtitles",
                    "Scene controls. Options, Skip. R1, History. square, Hide Subtitles. cross, Next Line",
                    "Scene controls. Options, Skip. L1, Select Scene. square, Hide Subtitles"], repr(heard))
    check("and kept for the read key while the scene lasts", told.story_controls is not None)
finally:
    sf.buttons.name = real_name

# Story's Costume Settings, as read on 2026-10-05: each fighter's name in a
# block with a Costume row and a Color row.
def costume_block(n, name, lit_row):
    block = (8000 + 100 * n, 8001 + 100 * n, 8999)
    out = [sf.TextItem(name, 692, 260 + 98 * n, WHITE, 5, chain=(8010 + 100 * n, 8011 + 100 * n) + block,
                       part="charaName")]
    for r, label in enumerate(("Costume", "Color")):
        row = (8020 + 100 * n + r, 8030 + 100 * n)
        tint = GOLD if lit_row == r else GREY
        out += [sf.TextItem(label, 876, 207 + 98 * n + 44 * r, tint, 6,
                            chain=(8040 + 100 * n + r, 8050 + 100 * n + r) + row + block, part="labelTitleElement"),
                sf.TextItem("Story Specific", 1166, 211 + 98 * n + 44 * r, tint, 6,
                            chain=(8060 + 100 * n + r, 8070 + 100 * n + r) + row + block, part="labelElement")]
    return out


def costume_screen(n, r):
    hint = sf.TextItem(" Revert all to Story Specific Costumes", 962, 915, WHITE, 4, chain=(8900, 8901, 8999),
                       buttons=((4, "Revert all to Story Specific Costumes"),))
    return costume_block(0, "RYU", r if n == 0 else None) + costume_block(1, "KEN", r if n == 1 else None) + [hint]


for screen in (costume_screen(0, 0),):
    pass
check("the fighter beside the lit row", sf.row_owner(costume_screen(1, 1)) == "KEN"
      and sf.row_owner(costume_screen(0, 0)) == "RYU")
real_name = sf.buttons.name
sf.buttons.name = {4: "square"}.get
try:
    said = [x for _, x in narrate([(0.0, costume_screen(0, 0)), (1.0, costume_screen(0, 1)),
                                   (2.0, costume_screen(1, 0)), (3.0, costume_screen(1, 1))])]
finally:
    sf.buttons.name = real_name
check("a fighter's name before their rows, once, and square's job on arriving",
      said == ["RYU. Costume. Story Specific. square, Revert all to Story Specific Costumes",
               "Color. Story Specific", "KEN. Costume. Story Specific", "Color. Story Specific"], repr(said))

# Alt C: every button hint on screen in words, top to bottom.
real_name = sf.buttons.name
sf.buttons.name = {4: "square", 14: "Options", 8: "L1"}.get
try:
    hints_screen = [sf.TextItem("  Fighter Profile", 1310, 948, WHITE, 4, chain=(9000, 9001, 9009),
                                buttons=((4, "Fighter Profile"),)),
                    sf.TextItem("Fight Request OFF", 845, 947, WHITE, 4, chain=(9010, 9011, 9019),
                                buttons=((14, "Fight Request OFF"),)),
                    sf.TextItem("  Search Tournament: ---", 100, 182, WHITE, 4, chain=(9020, 9021, 9029),
                                buttons=((8, "Search Tournament: ---"),)),
                    sf.TextItem("ARCADE", 442, 219, GOLD, 4, chain=(9030, 9031, 9039))]
    check("the screen's button hints, top to bottom",
          sf.button_hints(hints_screen) == ["L1, Search Tournament: ---", "Options, Fight Request OFF",
                                            "square, Fighter Profile"], repr(sf.button_hints(hints_screen)))
finally:
    sf.buttons.name = real_name

# A button drawn alone in its field lends itself to the words beside it.
mem = FakeMemory()
root = display_object(mem, 0, 0, 0, WHITE)
request = display_object(mem, root, 845, 947, WHITE)
lone_field = text_field(mem, display_object(mem, request, 0, 0, WHITE), 0, 0, [" "])
text_field(mem, display_object(mem, request, 0, 0, WHITE), 0, 0, ["Fight Request OFF"])
lone_reader = sf.ScaleformText(mem, MODULE)
lone_items = [sf.TextItem(" ", 845, 947, WHITE, 4, chain=(1, 2, 3, 4), buttons=((14, ""),)),
              sf.TextItem("Fight Request OFF", 900, 947, WHITE, 4, chain=(5, 6, 3, 4))]
lone_reader._lend_lone_buttons(lone_items)
check("a lone button picture becomes the button of the words beside it",
      lone_items[1].buttons == ((14, "Fight Request OFF"),), repr(lone_items[1].buttons))

# Quick reads sweep only the block sizes text has been found in; a full search
# finding text in another size adds it (2026-10-05).
big = FakeMemory(size=0x41000)
big_root = display_object(big, 0, 0, 0, WHITE)
text_field(big, display_object(big, big_root, 100, 100, WHITE), 0, 0, ["In a big block"])
big_reader = sf.ScaleformText(big, MODULE)
first_quick = [it.text for it in big_reader.items(quick=True)]
full_read = [it.text for it in big_reader.items()]
then_quick = [it.text for it in big_reader.items(quick=True)]
check("a block of a size never holding text is left out of quick reads until a full search finds text there",
      first_quick == [] and full_read == ["In a big block"] and then_quick == ["In a big block"]
      and big_reader.learned_block_sizes == {0x41000}, repr((first_quick, full_read, then_quick)))

# The Gallery's Good Luck Charms list has a "Battle Items" entry; it is no
# Survival Battle Items screen, whose description follows each name.
charms = [sf.TextItem("Good Luck Charms", 157, 331, GOLD, 5, chain=(9500, 9501, 9509)),
          sf.TextItem("Battle Items", 888, 373, GREY, 5, chain=(9510, 9511, 9519)),
          sf.TextItem("Colors", 888, 300, GOLD, 5, chain=(9520, 9521, 9519)),
          sf.TextItem("View the Good Luck Charms you obtained in Fighting Chance.", 110, 992, WHITE, 4,
                      chain=(9530, 9531, 9539))]
check("the Gallery's Battle Items entry is not Survival's screen",
      not sf.on_battle_items(charms) and sf.on_battle_items(battle_items()))
check("so moving there says no description after the entry",
      [x for _, x in narrate([(0.0, charms), (0.2, charms), (1.5, charms)])] == ["Good Luck Charms. Colors"])

# Inside a Good Luck Charms category: the item lit in the list, and the panel
# above it naming that item and what it does.
def charm_screen(lit, panel_name, info):
    names = ["Mini Psycho Drive", "Knife"]
    out = [sf.TextItem("Good Luck Charms", 157, 331, GOLD, 5, chain=(9600, 9601, 9609)),
           sf.TextItem(panel_name, 742, 230, WHITE, 5, chain=(9610, 9611, 9619), part="goodsNameElement"),
           sf.TextItem(info, 742, 280, WHITE, 5, chain=(9620, 9621, 9619), part="goodsInfoElement")]
    out += [sf.TextItem(n, 491, 440 + 42 * i, GOLD if n == lit else GREY, 6, chain=(9630 + i, 9640 + i, 9650 + i, 9659),
                        part="goodsNameElement") for i, n in enumerate(names)]
    return out


DRIVE = "Gradually fills the V-Gauge during battle.\nA portable Psycho Drive."
KNIFE = "Raises attack power a little."
check("an item's description is the panel's, once it shows that item",
      sf.charm_description(charm_screen("Knife", "Knife", KNIFE)) == (True, KNIFE)
      and sf.charm_description(charm_screen("Knife", "Mini Psycho Drive", DRIVE)) == (True, None)
      and sf.charm_description(charm_screen("Knife", "Knife", KNIFE)[1:]) == (False, None))
dwell = [(0.0, charm_screen("Mini Psycho Drive", "Mini Psycho Drive", DRIVE)),
         (0.5, charm_screen("Knife", "Mini Psycho Drive", DRIVE)), (0.7, charm_screen("Knife", "Knife", KNIFE)),
         (1.2, charm_screen("Knife", "Knife", KNIFE)), (1.6, charm_screen("Knife", "Knife", KNIFE)),
         (3.0, charm_screen("Knife", "Knife", KNIFE))]
check("a second on an item says what it does, once; moving on sooner says nothing more",
      [x for _, x in narrate(dwell)] == ["Good Luck Charms. Mini Psycho Drive", "Knife", KNIFE.replace(chr(10), " ")],
      repr(narrate(dwell)))

print()
print("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED")
sys.exit(0 if ok else 1)
