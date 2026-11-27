"""What Scaleform is drawing, read straight out of the running game.

The interface is Scaleform GFx, which keeps its text and its display tree well
away from anything Unreal describes, so the object reader in `unreal.py` cannot
see it. The pixel reader rebuilds the screen from a picture. This reads the real
thing instead: each text field's exact text, where it sits, the colour it is
tinted, and which one is selected. No recognition, so no misreadings, and it
does not need the game in front.

How it is found, all confirmed against this build:

- Every text field owns a DocView, whose first eight bytes point at its class's
  function table inside the executable. That address is the same for every
  DocView, so sweeping the heap for it finds every text field at once.
  Scaleform allocates from small read-write pages, about 360 MB of them, and
  the sweep takes a third of a second.
- The DocView holds the StyledText, which holds the paragraphs, each a pointer
  to UTF-16 text and a length that counts the terminator.
- The DocView also points at a listener, and 0x98 bytes before the listener
  sits a pointer back to the text field that owns it. On the main menu the
  listener happens to live inside the field, 0x2F0 in, and the first version
  of this reader relied on that. Dialogs, the header and the profile panel
  allocate it separately, anywhere up to megabytes away, which is why the Exit
  prompt read as nothing. From the field, every display object points at its
  parent and at its render node, and the node's data holds a 2 by 4 transform
  in twips and a colour transform. Each also keeps an array of its children,
  sixteen bytes an entry, with the count beside it.
- Multiplying the transforms and colours from the field up to the root gives
  the position on the 1920 by 1080 stage and the tint the text is drawn with.

Two ways of marking a selection, each found by recording memory while the user
moved and keeping what followed the selection:

- A menu entry is tinted by the multiplier 1.0, 0.89, 0.549, which is RGB 255,
  227, 140, the gold the pixel reader already looks for. Unselected entries on
  the main menu sit at 0.27 grey.
- A dialog's buttons are not tinted. The selected one is drawn with a gold
  outline and a dark fill, which in memory is four more children on the
  button, with its label moved one level further down inside them. The
  labels themselves stay plain, so the choice is read off the buttons'
  structure by comparing each with its neighbours.

DocViews from screens that have closed stay in the heap until overwritten. They
fail the walk to a render node, or come out detached, hidden or transparent,
and are dropped unless asked for. Hidden means a parent's render node has its
visible bit clear. The text field's own bit does not count: it is clear on the
Exit prompt's question while the question is on screen, whereas a date line
that never shows on the main menu is hidden by the container above it.
"""

from __future__ import annotations

import bisect
import ctypes
import functools
import json
import math
import re
import struct
import threading
import time
from collections import Counter, defaultdict
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import buttons
from .memory import MEM_COMMIT, MEM_FREE, ProcessMemory, Region, find_pid

EXE = "StreetFighterV.exe"
GAME_PATH_HINT = r"Binaries\Win64"

# Function tables, as offsets into the executable.
DOCVIEW_VTABLE = 0x34C8568
STYLED_TEXT_VTABLE = 0x34C8530

# Field offsets, 64-bit.
DOCVIEW_TEXT = 0x10          # StyledText*
DOCVIEW_LISTENER = 0x20      # listener belonging to the owning text field
DOCVIEW_SIZE = 0x88          # two floats, the text box's width and height in twips
LISTENER_OWNER = -0x98       # pointer to that field, relative to the listener
TEXT_PARAGRAPHS = 0x18       # array of Paragraph*
TEXT_PARAGRAPH_COUNT = 0x20
PARAGRAPH_CHARS = 0x00       # UTF-16 text, then its length counting the terminator
PARAGRAPH_SIZE = 0x08
PARAGRAPH_ENDS = ("\0", "\r")
PARAGRAPH_RUNS = 0x20        # format runs: start, length, TextFormat*, each 0x18 bytes
PARAGRAPH_RUN_COUNT = 0x28
RUN_STRIDE = 0x18
FORMAT_IMAGE = 0x30          # the picture drawn in place of the run's character, if any
IMAGE_URL = 0x50             # String, a pointer tagged in its low two bits
STRING_SIZE = 0x00           # its data: length (top bit a flag), refcount, then the chars
STRING_CHARS = 0x0C
MAX_RUNS = 64
DISPLAY_PARENT = 0x38
DISPLAY_RENDER_NODE = 0x48
# The name handle, holding the instance name the interface gives the object
# ("moneyLabelElement", "reward"): an ASString node at +0x10, whose first
# field points at the name's characters. Found on 2026-10-04 by following
# pointers out of the header's objects to readable strings.
DISPLAY_NAME = 0x70
NAME_HANDLE_NAME = 0x10
MAX_NAME = 64
NAME_CACHE_LIMIT = 20000
PART_DEPTH = 2
DISPLAY_CHILDREN = 0xD8      # array of children, an object pointer per entry
DISPLAY_CHILD_COUNT = 0xE0
DISPLAY_CHILD_STRIDE = 16
RENDER_NODE_DATA = 0x10
NODE_FLAGS = 0x0A            # u16; bit 0 set while visible, for parents at least
NODE_MATRIX = 0x10           # 2 by 4 floats: sx, shx, 0, tx / shy, sy, 0, ty
NODE_CXFORM = 0x50           # multiply r, g, b, a then add r, g, b, a
NODE_BOUNDS = 0x70           # two rectangles of four floats, its approximate bounds

NODE_VISIBLE = 0x0001
# A movie's root carries these in its flag word, 0x1801 while showing and
# 0x1800 while hidden. A screen that closes can leave a subtree cut loose from
# its movie with its render state intact: after each Versus match the previous
# result screen stayed behind whole, looking shown, and was read in place of the
# new one. Its top object has no parent and flags of 0 or 1. In the recordings
# every one of 6,105 texts on screen hung from a root with these bits.
MOVIE_ROOT_FLAGS = 0x1800
TWIPS_PER_PIXEL = 20.0
# A slider drawn as cells, Screen Settings' Screen Brightness the first seen:
# its row holds a track of empty cells a fixed step apart along x (ten, 28
# pixels apart) and, laid over it, a group with one filled cell per level at
# the same positions and a marker just short of the last. The level is the
# filled cells and the most it can be is the track's. No text says either,
# so the row read as its label alone (2026-09-17).
SLIDER_MIN_CELLS = 5
SLIDER_STEP = (10.0, 60.0)
SLIDER_ALIGN = 0.5          # how exactly a filled cell sits on a track cell's place
SLIDER_DEPTH = 3            # how far under the row to look for the track
# A row found holding no slider is not looked through again for this long, so
# a gold menu entry with nothing beside it costs one walk rather than one a read.
SLIDER_MISS_FOR = 10.0
STAGE_WIDTH, STAGE_HEIGHT = 1920, 1080

HIGHLIGHT_TINT = (1.0, 0.89, 0.549)
TINT_TOLERANCE = 0.05
UNAVAILABLE_GREY = 0.6

# Labels longer than this are not answers on a button. It keeps the choice rule
# off the banner, whose date line and title sit side by side like two buttons.
CHOICE_TEXT_LIMIT = 24
# A prompt's chosen button has its outline and fill as extra children, six in
# all, with its label inside a layer, two levels under the row holding it.
CHOSEN_BUTTON_CHILDREN = 6
LONE_BUTTON_NESTING = 2
# A grid's selected tile has to be this much brighter, as the sum of its red,
# green and blue times its alpha, than the next brightest. The Favorite
# Character grid gives 3.0 against 2.25. Its text box must also be the same
# size as most of the others', which a heading above a list of entries is not.
BRIGHT_GROUP_MIN = 3
BRIGHTNESS_MARGIN = 0.3
# A Fighter Profile's lists draw the row the cursor is on in black over a lit
# bar and every other row in white. A label counts as black at or under
# DARK_LABEL in each of red, green and blue, the others as light at or over
# LIGHT_LABEL, and either only while at least half opaque.
DARK_LABEL = 0.05
LIGHT_LABEL = 0.5
OPAQUE_LABEL = 0.5

# Layout placeholders the game leaves in its templates, such as the run of
# lower-case w inside every prompt and the capital Ws on the Training loading
# screen. They are never drawn, and their render state cannot tell them apart
# from the prompt's question, whose own node is marked hidden in just the same
# way while it shows. So they are recognised by what they say.
PLACEHOLDER_MIN_LENGTH = 8
PLACEHOLDER_W_SHARE = 0.8
# The description line holds "www" for a read as it changes, and with nothing
# selected that change was said: "www" in Sound Settings (2026-10-03), and in
# Training's pause menu. Nothing but lower-case w is a placeholder however short.
PLACEHOLDER_SHORT = 3


def is_placeholder(text: str) -> bool:
    letters = [c for c in text if not c.isspace()]
    if len(letters) >= PLACEHOLDER_SHORT and set(letters) == {"w"}:
        return True
    if len(letters) < PLACEHOLDER_MIN_LENGTH:
        return False
    return sum(c in "wW" for c in letters) >= PLACEHOLDER_W_SHARE * len(letters)

# The line describing the selected entry, which every menu with the shared
# footer draws at (110, 992).
FOOTER_TOP = 960
FOOTER_RIGHT = 400
# More changed text than this at once is a new screen, not a move onto one thing.
MOVE_TEXT_LIMIT = 3

PAGE_READWRITE = 0x04
# Scaleform's pages are all well under this. Larger read-write regions are
# engine and driver allocations with nothing of the interface in them.
HEAP_PAGE_LIMIT = 0x100000
# Scaleform takes memory from the system in whole 64 KB chunks plus one 4 KB
# page: 0x11000, 0x21000, 0x31000. Every text field seen lives in a block of
# that shape, and there are only several hundred, about 70 MB against 360 MB
# for every page, so a quick read sweeps those alone.
SCALEFORM_CHUNK = 0x10000
# The block sizes text fields have been seen in. Late in a seven-hour session
# on 2026-10-05 the blocks had grown to 2,924 (661 MB), 2,253 of them 0x41000
# and none of those holding text: every text field was in a 0x11000, 0x21000
# or 0x31000 block. Sweeping those alone took 18 ms against 184, so quick
# reads sweep only the sizes text has been found in; a full search finding
# text in another size adds it (`ScaleformText._learn_block_sizes`).
TEXT_BLOCK_SIZES = frozenset({0x11000, 0x21000, 0x31000})
SCALEFORM_EXTRA = 0x1000


def _block_shaped(size: int) -> bool:
    return size <= HEAP_PAGE_LIMIT and size % SCALEFORM_CHUNK == SCALEFORM_EXTRA and size > SCALEFORM_CHUNK


# How often to walk the address space for blocks Scaleform has newly taken.
PAGE_REFRESH = 1.0
# A move brings the walk forward, since what the cursor lands on can be new
# text in a block taken that moment: scrolling a fighter list builds the row
# scrolled to, and it was heard anywhere up to a second late, whenever the
# next walk fell (2026-09-30). A walk takes about 76 ms. This is the least
# time between walks brought forward, so a screen whose selection keeps
# changing cannot keep one running all the time.
PAGE_REFRESH_SOON = 0.15

MAX_PARAGRAPHS = 512
MAX_PARAGRAPH_CHARS = 4096
MAX_DEPTH = 40
MAX_CHILDREN = 4096


@dataclass
class TextItem:
    text: str
    x: float                 # stage pixels, the text field's origin
    y: float
    tint: tuple[float, float, float, float]   # effective colour multiplier
    depth: int               # the field plus each parent above it
    docview: int = 0
    chain: tuple[int, ...] = ()   # the field, then each parent up to the root
    chosen: bool = False     # the selected button of a group, by structure
    group: int = 0           # the container holding that group of buttons
    hidden: bool = False     # a parent is switched off
    box: tuple[float, float] = (0.0, 0.0)   # the text box's width and height in pixels
    slot: int = 0            # the picture tile this text names, when it names one
    ticked: bool | None = None   # a checklist entry's box, when it has one
    rooted: bool = True      # the chain ends at a movie's root, not a subtree cut loose from one
    note: str = ""           # said after the text in place of a tick or unavailability: "Already purchased"
    row: int = 0             # the list row whose highlight bar marked this text, when one did
    buttons: tuple = ()      # controller buttons drawn in it: (pad key number, the words after it)
    part: str = ""           # the interface's name for the element holding it: "reward", "progress"

    @property
    def highlighted(self) -> bool:
        return all(abs(c - h) <= TINT_TOLERANCE for c, h in zip(self.tint, HIGHLIGHT_TINT))

    @property
    def selected(self) -> bool:
        return self.highlighted or self.chosen

    @property
    def unavailable(self) -> bool:
        """Drawn in the plain 0.6 grey this interface gives what cannot be chosen:
        songs in the menu music list that are not yours, and Replay Saved
        Status in the Training pause menu before there is a replay."""
        r, g, b, _a = self.tint
        return abs(r - UNAVAILABLE_GREY) <= TINT_TOLERANCE and abs(r - g) < 0.02 and abs(r - b) < 0.02

    @property
    def on_stage(self) -> bool:
        return 0 <= self.x < STAGE_WIDTH and 0 <= self.y < STAGE_HEIGHT

    @property
    def shown(self) -> bool:
        """Attached to a movie, not hidden, not transparent, on the stage, and real text."""
        return (
            self.depth >= 2
            and self.rooted
            and not self.hidden
            and self.tint[3] > 0.01
            and self.on_stage
            and bool(self.text.strip())
            and not is_placeholder(self.text)
        )


def footer(items: list[TextItem]) -> TextItem | None:
    """The description line under the menu, if this screen has one."""
    return next((it for it in items if it.y >= FOOTER_TOP and it.x < FOOTER_RIGHT), None)


BUTTON_HINT_TOP = 850
BUTTON_HINT_LENGTH = 30


def is_button_hint(it: TextItem) -> bool:
    """A controller hint low on the screen: a button's picture, left as the
    game's space, then a few words (" Sub Menu", "  Fighter Profile")."""
    text = it.text
    return (it.y >= BUTTON_HINT_TOP and text[:1].isspace() and "\n" not in text
            and 0 < len(text.strip()) <= BUTTON_HINT_LENGTH)


def selection_key(items: list[TextItem]):
    """What changes when the cursor moves, and does not change on its own.

    The selected text is the usual sign. It is not enough by itself: the main
    menu's icon row, Options, Gallery, Message Log, Login and Exit, carries no
    text, so moving along it selects nothing readable. The description line
    changes either way, while the adverts that rotate in the banner change
    neither.
    """
    foot = footer(items)
    return (
        tuple((it.text, it.slot, it.ticked, it.note) for it in items if it.selected),
        foot.text if foot else None,
    )


# The main menu's banner, the picture in the middle, names the mode or icon the
# cursor is on at (799, 452), and between moves rotates through adverts
# ("Nostalgia Collection", "Fighting Chance", "UPGRADE KIT AVAILABLE NOW"), some
# with a date line sliding in along y 191. The cursor's mark stays on the
# banner as its text changes, so each advert read as a move: one every five
# seconds while the user sat on Gallery (2026-09-22). A move changes the
# description line too, and an advert does not; see `Narrator.step`.
# The mode the cursor is on leaves its place in the list for the banner, and
# once the banner goes back to its adverts its name is nowhere on screen: with
# the cursor on Battle Settings every advert was read (2026-09-23). So one of
# these may be missing.
MAIN_MENU_ENTRIES = ("ARCADE", "STORY", "VERSUS", "CHALLENGES", "TRAINING", "BATTLE SETTINGS", "CFN", "SHOP")
BANNER_ROWS = (191.0, 452.0)
BANNER_ROW_TOLERANCE = 2.0
# With the cursor on the banner itself each advert brings a description line
# of its own ("Begin the game mode displayed in the Information section.", "In
# a mysterious palace run by Rose, Menat awaits..."), so the description moves
# with it. Coming back from the shop leaves the cursor there, and the adverts
# were read again (2026-09-23). What the banner showed before tells them apart:
# the name of a mode or icon means the cursor has just come, an advert that it
# is only rotating.
MAIN_MENU_NAMES = frozenset(MAIN_MENU_ENTRIES + (
    "BATTLE LOUNGE", "RANKED MATCH", "CASUAL MATCH", "OPTIONS", "GALLERY", "MESSAGE LOG", "LOGIN", "EXIT"))


def banner_texts(items: list[TextItem]) -> set[str]:
    """What the main menu's banner says while marked as the selection, or nothing off that menu."""
    shown = [it for it in items if it.shown]
    present = set(MAIN_MENU_ENTRIES) & {it.text.strip() for it in shown}
    if len(present) < len(MAIN_MENU_ENTRIES) - 1:
        return set()
    return {" ".join(it.text.split()) for it in shown if it.chosen and not it.highlighted
            and any(abs(it.y - row) <= BANNER_ROW_TOLERANCE for row in BANNER_ROWS)}


def _where(it: TextItem):
    # The tile counts as well as the text: two locked stages side by side are
    # both named "???", and moving between them is still a move.
    return (round(it.x), round(it.y), it.text, it.slot)


def phrase(texts: list[str]) -> str:
    """Join pieces into one sentence without doubling their punctuation."""
    out = ""
    for text in (t.strip().replace("\n", " ") for t in texts):
        if not text:
            continue
        if out:
            out += " " if out[-1] in ".?!:" else ". "
        out += text
    return out


ROW_SAME_COLUMN = 20   # texts in a lit row this close across are one above the other


def left_to_right_rows(items: list[TextItem]) -> list[TextItem]:
    """`items` in order, but a list row's texts together and left to right.

    A table row lit by its highlight bar was read top to bottom, which in a
    Fighter Profile's tables put the fighter last: "EXP 750/1600. Lv. 12.
    KEN". The user asked for the row as drawn: "KEN. Lv. 12. EXP 750/1600"
    (2026-09-23). Texts one above the other in a row stay top to bottom, as a
    Command List move's name over its command.
    """
    def across(a, b):
        if abs(a.x - b.x) <= ROW_SAME_COLUMN:
            return (a.y > b.y) - (a.y < b.y)
        return -1 if a.x < b.x else 1

    out, placed = [], set()
    for it in items:
        if id(it) in placed:
            continue
        same = (sorted((o for o in items if o.row and o.row == it.row), key=functools.cmp_to_key(across))
                if it.row else [it])
        out += same
        placed.update(id(o) for o in same)
    return out


def _unique(texts: list[str]) -> list[str]:
    """Each text once, in order. Some screens draw a title in three layers."""
    seen = set()
    return [t for t in texts if not (t in seen or seen.add(t))]


def prompt_message(items: list[TextItem]) -> list[str]:
    """What an open prompt says besides its buttons, for the read key.

    The same texts a prompt's opening reads before its answer: the rest of the
    panel holding the chosen button's group. Alt R used to say only the answer,
    "Next", and the user asked for the message again with it.
    """
    shown = [it for it in items if it.shown]
    out = []
    for button in shown:
        if not (button.chosen and button.group and button.group in button.chain):
            continue
        at = button.chain.index(button.group)
        if at + 1 >= len(button.chain):
            continue
        panel = button.chain[at + 1]
        out += [it.text for it in shown
                if not it.selected and panel in it.chain and button.group not in it.chain]
    return _unique(out)


def landed_on(
    before: list[TextItem], after: list[TextItem], recent_groups: frozenset = frozenset()
) -> list[str]:
    """What to say for a move from the `before` screen to the `after` one.

    Whatever has newly become selected. Only newly: a prompt opened from the
    Training pause menu leaves Go to Main Menu gold behind it, and that is not
    news. When a group of buttons appears that was not there before, the rest
    of the panel holding it comes first, which is how a prompt's question gets
    read as it opens. The question can appear a moment before its buttons, so
    it is read whether or not it is new; the other buttons are left out.

    With nothing newly selected, silence if something still is, or if a prompt
    has just closed: the button hints that come back then are not a move.
    Otherwise the text that changed with the move, which is how an icon gets
    its name: the banner switches to OPTIONS or EXIT as the icon is reached.
    Failing that, the description line, but only if it changed. Between one
    button losing the selection and the next gaining it, neither label exists
    for a moment, and that is not worth saying anything about.

    `recent_groups` are button groups a caller has seen lately. A read that
    lands in that moment between buttons would otherwise make the prompt look
    newly opened on the next move, and its question would be read again.
    """
    old = {_where(it) for it in before}
    was_lit = {_where(it): it.ticked for it in before if it.selected}
    # The main menu's banner brightens from the 0.27 its entries are drawn in
    # to white as it takes the name of the mode you are on, and passes through
    # the same 0.6 grey that marks an entry which cannot be chosen. Landing on
    # it mid-fade said "TRAINING. Unavailable" on returning from Training. A
    # grey that was already there a read ago is a real one: nothing fades that
    # slowly, and the rows of a list are grey before the cursor reaches them.
    was_grey = {(it.text, it.slot) for it in before if it.unavailable}
    lit = [it for it in after if it.selected]
    # Ticking the entry you are on changes nothing but its box, so that is
    # said on its own, without the name you already heard.
    toggled = [it for it in lit if _where(it) in was_lit and it.ticked is not None
               and was_lit[_where(it)] is not None and was_lit[_where(it)] != it.ticked]
    if toggled:
        return [tick_word(it.ticked) for it in toggled[:1]]
    # A new button assigned to the Controller Setting row you are on changes
    # only its note, "left bumper" where it was "none", so that is said, with
    # the row the button was taken from. A note arriving where there was none
    # is the layout being read for the first time, not a change.
    was_note = {_where(it): it.note for it in before if it.selected}
    renoted = [it for it in lit if was_note.get(_where(it)) and it.note and was_note[_where(it)] != it.note]
    if renoted:
        it = renoted[0]
        old_notes = {i.text: i.note for i in before if i.note}
        donor = next((i.text for i in after if i is not it and i.note != old_notes.get(i.text)
                      and old_notes.get(i.text) == it.note), None)
        return [f"{it.note}, moved from {donor}" if donor and it.note != BUTTON_NONE else it.note]
    fresh = left_to_right_rows([it for it in lit if _where(it) not in was_lit])
    # A fighter list's cell can be read in two goes, the name a read before
    # its score and time, which sat in a block not yet walked: "GUILE", then
    # "SCORE 195400. TIME..." alone, the second cutting the first off
    # (2026-09-30). When what is new shares a cell with a fighter's name
    # already lit, the name is said again with it. A cell holds one fighter's
    # name: character select's two sides hang from one holder, and taking that
    # for a cell said "KOLIN. KEN" as player 1 moved.
    #
    # The other way about too: a fighter's name new, the rest of its cell lit
    # before. Moving up Trials' fighter list scrolls a row in where the last
    # one was, and DHALSIM's "10/10" sat exactly where LAURA's had, so only
    # "DHALSIM" was said (2026-10-04). A new name brings its whole cell.
    if fresh:
        names = fighter_names()
        holding: dict[int, set[str]] = defaultdict(set)
        for it in after:
            if it.text.strip() in names:
                for obj in it.chain[1:CELL_DEPTH]:
                    holding[obj].add(it.text.strip())
        cells = {obj for it in fresh for obj in it.chain[1:CELL_DEPTH] if len(holding.get(obj, ())) == 1}
        new_name = any(it.text.strip() in names for it in fresh)
        kept = [it for it in lit if _where(it) in was_lit and (new_name or it.text.strip() in names)
                and cells.intersection(it.chain[1:CELL_DEPTH])]
        if kept:
            chosen = {id(it) for it in kept + fresh}
            fresh = left_to_right_rows([it for it in lit if id(it) in chosen])
    if fresh:
        old_groups = {it.group for it in before if it.chosen} | set(recent_groups)
        new_groups = {it.group for it in fresh if it.chosen and it.group not in old_groups}
        panels = set()
        for it in fresh:
            if it.group in new_groups and it.group in it.chain:
                at = it.chain.index(it.group)
                if at + 1 < len(it.chain):
                    panels.add(it.chain[at + 1])
        intro = [
            it.text
            for it in after
            if not it.selected
            and panels.intersection(it.chain)
            and not new_groups.intersection(it.chain)
        ]
        named = []
        seen = set(intro)
        for it in fresh:
            if it.text in seen:
                continue
            # A prompt's only button taking the selection again while the
            # prompt stays open is not a move, there being nowhere to move to.
            # The Fighter ID error's Next flickered between its chosen and
            # plain drawing three seconds in, and "Next" cut off the message.
            if (it.chosen and it.group in recent_groups and it.group in it.chain
                    and not any(other is not it and it.group in other.chain for other in after)):
                continue
            seen.add(it.text)
            named.append(it.text)
            if it.note:
                named.append(it.note)
            elif it.unavailable and (it.text, it.slot) in was_grey:
                named.append("Unavailable")   # its tick cannot be changed, so it goes unsaid
            elif it.ticked is not None:
                named.append(tick_word(it.ticked))
        return _unique(intro) + named
    if lit or recent_groups or any(it.chosen for it in before):
        return []
    foot = footer(after)
    changed = [it for it in after if it is not foot and _where(it) not in old]
    # A button hint changing is not a move. The game's first frame is " Sub
    # Menu" alone on black, and it was said at every launch.
    named = [it.text for it in changed if not is_button_hint(it)]
    if named and len(changed) <= MOVE_TEXT_LIMIT:
        return _unique(named)
    was = footer(before)
    if foot and (was is None or was.text != foot.text):
        # CFN's entries are pictures, so its description line is all that
        # changes as the cursor moves; the game's own text says whose it is.
        title = entry_title(foot.text)
        return [title, foot.text] if title else [foot.text]
    return []


# ------------------------------------------------------------------ checklists
#
# The menu music list is a checklist. Each song's row holds four parts: its
# background, the highlight bar, the holder of its name, and to the left of
# the name a tick box. The box holds two parts, the second of which holds
# three when the song is ticked and two when it is not: the tick itself is
# removed. Recorded while one song was unticked and ticked back and the whole
# list was unticked and ticked again, with the screenshots agreeing each time.

TICKED_PARTS = 3
UNTICKED_PARTS = 2
CHECKLIST_SAMPLE = 12


def tick_word(ticked: bool) -> str:
    return "Ticked" if ticked else "Not ticked"


def _tick_box(children, parts, skip=None):
    """A row's tick box and the part inside it that holds the tick, if it has one.

    The shape is common, a bare shape and a holder, and the Sound Settings tabs
    and volume rows have it too. What sets the tick box apart is inside the
    holder: two bare shapes, the box itself, and when ticked a third part with
    something in it, the tick.
    """
    for part in parts:
        if part == skip:
            continue
        inside = children(part)
        if len(inside) != 2 or children(inside[0]):
            continue
        marks = children(inside[1])
        if len(marks) not in (TICKED_PARTS, UNTICKED_PARTS):
            continue
        if children(marks[0]) or children(marks[1]):
            continue
        if len(marks) == TICKED_PARTS and not children(marks[2]):
            continue
        return part, inside[1]
    return None


def tick_state(children, x_of, chain, alike_needed: int = 2) -> bool | None:
    """Whether the checklist entry whose label has this chain is ticked.

    None unless the label's row has a tick box to the left of the label, and
    at least `alike_needed` other rows in the same list have one too, so a row
    that merely happens to be built alike on some other screen is not read as
    a checklist. Random Stage Settings' Setting menu has two rows, DEFAULT
    and Setting 1, and asks for one.
    """
    if len(chain) < 4:
        return None
    holder, row, rows = chain[1], chain[2], chain[3]
    found = _tick_box(children, children(row), skip=holder)
    if found is None:
        return None
    box, marks = found
    box_x, label_x = x_of(box), x_of(holder)
    if box_x is None or label_x is None or box_x >= label_x:
        return None
    alike = sum(
        1 for other in children(rows)[:CHECKLIST_SAMPLE]
        if other != row and _tick_box(children, children(other)) is not None
    )
    if alike < alike_needed:
        return None
    return len(children(marks)) == TICKED_PARTS


# ----------------------------------------------------------------- picture grids
#
# The Favorite Stage grid is pictures: eighteen tiles of seven parts each, with
# no text on any of them, and a label under the grid naming the stage the
# cursor is on. On the selected tile the picture is at full brightness and a
# yellow outline is switched on; on every other tile the picture is dimmed to
# 0.4 and the outline is off. The label is the nearest text to the grid in the
# display tree, five levels apart, where the category tab above is seven.
#
# These work on callables rather than on the reader so a recording can be
# replayed through them: `children(obj)` lists an object's children, and
# `appearance(obj)` gives its own colour multiplier and flag word, or None.

GRID_MIN_TILES = 4
SHORT_LIST_ROWS = 2   # a list's highlight bar is read from this many rows, strictly below four
PART_SHOWN_ALPHA = 0.01   # a row's part at or under this alpha counts as off
# The pause menu's Command List, recognised by its note, and its move rows:
# sixteen parts in play, each part a background and a holder.
COMMAND_LIST_NOTE = "All commands assume the character is facing right."
MOVE_ROW_MIN_PARTS = 8
MOVE_ROW_PART_CHILDREN = 2
GRID_SEARCH_LIMIT = 6000
# The walk runs on the thread that keeps the block list current, so it must not
# run long. While a screen is torn down its objects can point into garbage, and
# an unbounded walk stalled that thread: back on stage select after character
# select, its text sat in new blocks the list never learned about, and memory
# narration went silent.
GRID_WALK_SECONDS = 0.25
GRID_NAME_REACH = 6
GRID_TAB_REACH = 7    # the stage grids' tab, "ALL" or "SFV Main Stages", two levels past the stage's name

# Battle Settings, Random Stage Settings: a stage grid like Favorite Stage's,
# each tile its cursor outline, its picture, and places for badges, where a
# stage not owned carries a shopping cart as a picture in the fifth part. A
# stage left out of random selection has its picture dimmed to 0.4, and
# confirm switches it; Dojo is dimmed and confirm there says "Your selection
# is currently unavailable". Worked out from the tile states logged while the
# user moved and switched Ring of Destiny off and on, against screenshots
# (2026-09-23). Said as the music list's are: "Ticked", "Not ticked".
RANDOM_STAGE_LINE = 'Adjust which stages can be picked when choosing "???" during stage selection.'
RANDOM_STAGE_PICTURE_PART = 2
RANDOM_STAGE_BADGE_PART = 4
RANDOM_STAGE_DIMMED = 0.5
RANDOM_STAGE_NOT_OWNED = "Not owned"
# The description lines of the two stage grids, Favorite Stage's and this one.
STAGE_GRID_LINES = ("Choose a favorite stage.", RANDOM_STAGE_LINE)


def random_stage_state(children, appearance, tile) -> tuple[bool, bool]:
    """(owned, included in random selection) for a Random Stage Settings tile."""
    parts = children(tile)

    def holds_picture(obj):
        seen = appearance(obj)
        return seen is not None and seen[1] & NODE_VISIBLE and children(obj)

    # Every tile's badge place holds an empty hidden shape; the cart is a
    # second child, shown, with the loaded picture inside it.
    owned = not (len(parts) > RANDOM_STAGE_BADGE_PART
                 and any(holds_picture(k) for k in children(parts[RANDOM_STAGE_BADGE_PART])))
    if len(parts) <= RANDOM_STAGE_PICTURE_PART:
        return owned, True
    seen = appearance(parts[RANDOM_STAGE_PICTURE_PART])
    included = seen is None or seen[0][0] > RANDOM_STAGE_DIMMED
    return owned, included


def _remembering(children):
    """`children`, reading each object's list once however often it is asked."""
    known: dict[int, list[int]] = {}

    def kids(obj):
        if obj not in known:
            known[obj] = children(obj)
        return known[obj]

    return kids


def grid_tiles(children, obj, minimum: int = GRID_MIN_TILES) -> list[int]:
    """The tiles of `obj` if it is a grid: `minimum` or more children with the same number of parts."""
    inside = children(obj)
    if len(inside) < minimum:
        return []
    parts = [len(children(k)) for k in inside]
    usual = max(set(parts), key=parts.count)
    tiles = [k for k, n in zip(inside, parts) if n == usual]
    return tiles if usual >= 2 and len(tiles) >= minimum else []


def find_grids(children, roots, limit: int = GRID_SEARCH_LIMIT,
               seconds: float = GRID_WALK_SECONDS, tiles_of=grid_tiles) -> dict[int, list[int]]:
    """Containers holding four or more tiles built alike, by number of parts, or as `tiles_of` says."""
    kids = _remembering(children)
    grids = {}
    stack = list(roots)
    seen = set()
    deadline = time.monotonic() + seconds
    while stack and len(seen) < limit and time.monotonic() < deadline:
        obj = stack.pop()
        if obj in seen:
            continue
        seen.add(obj)
        stack.extend(kids(obj))
        tiles = tiles_of(kids, obj)
        if tiles:
            grids[obj] = tiles
    return grids


def selected_tile(children, appearance, tiles) -> int | None:
    """The one tile drawn differently from all the others, if it is the brighter."""
    looks = {}
    for tile in tiles:
        parts = []
        for part in children(tile):
            seen = appearance(part)
            parts.append(None if seen is None else (round(seen[0][0], 2), round(seen[0][3], 2), seen[1] & NODE_VISIBLE))
        looks[tile] = tuple(parts)
    kinds = sorted(set(looks.values()), key=lambda k: list(looks.values()).count(k), reverse=True)
    if len(kinds) != 2:
        return None
    usual, odd = kinds
    tally = list(looks.values())
    if tally.count(odd) != 1 or tally.count(usual) < GRID_MIN_TILES - 1:
        return None

    def presence(look):
        return sum(p[0] * p[1] + p[2] for p in look if p is not None)

    if presence(odd) <= presence(usual):
        return None
    return next(tile for tile, look in looks.items() if look == odd)


# The part of a list row the interface names as its highlight bar.
CURSOR_PART = "cursorElement"


def highlighted_row(children, appearance, rows, name=None) -> int | None:
    """The one row of a list whose highlight bar is switched on.

    In the menu music list every row has the same parts, and the second, the
    highlight bar, is visible on the row the cursor is on and hidden on every
    other. The songs that cannot be chosen are never gold, so this is the only
    sign of the cursor on them. Only visibility is compared, part by part,
    since the rows also differ in tint: some names are grey and some are not.

    A short list, two or three rows, is held to more: every part but one must
    be alike in visibility on every row. The command list's Normal Throw
    section has two moves, sixteen parts a row, and only the third part, on
    only the row the cursor is on, differs; with so few rows, any one part
    that happens to differ would otherwise be taken for the cursor.

    Where a row has a part the interface names "cursorElement", shown on one
    row alone, that part decides, given `name` to read names with; lists not
    yet seen with names keep the rule above. In the shop's lists the
    price's backing shows only on what you do not own, which made Ring of
    Justice the cursor's row wherever the cursor was (2026-10-04).
    """
    if len(rows) < SHORT_LIST_ROWS:
        return None
    parts = [children(row) for row in rows]
    width = len(parts[0])
    if width < 2 or any(len(p) != width for p in parts):
        return None
    looks = []
    for index in range(width):
        shown = []
        for row, row_parts in zip(rows, parts):
            seen = appearance(row_parts[index])
            if seen is None:
                break
            # A part switched on but wholly transparent is not shown: CFN's
            # timeline draws every entry's frame and background, fully
            # transparent but on the cursor's (2026-09-23).
            shown.append(bool(seen[1] & NODE_VISIBLE) and seen[0][3] > PART_SHOWN_ALPHA)
        else:
            looks.append(shown)
            continue
        looks.append(None)
    if name is not None:
        cursor = next((index for index in range(width) if name(parts[0][index]) == CURSOR_PART), None)
        shown = looks[cursor] if cursor is not None else None
        if shown is not None and shown.count(True) == 1:
            return rows[shown.index(True)]
    if len(rows) < GRID_MIN_TILES:
        differing = [shown for shown in looks if shown is None or len(set(shown)) > 1]
        if len(differing) != 1 or differing[0] is None or differing[0].count(True) != 1:
            return None
        return rows[differing[0].index(True)]
    for shown in looks:
        if shown is not None and shown.count(True) == 1:
            return rows[shown.index(True)]
    return None


def highlighted_mixed_row(children, appearance, container, name=None) -> int | None:
    """The row whose highlight bar is on, in a list whose rows differ in size.

    A Fighter Profile's list of pages mixes entries under a heading, three
    parts each, with entries that are headings themselves ("Character Level",
    "Fight Money Earned"), four parts; `grid_tiles` keeps only the usual size,
    so the cursor on a heading entry was never found and moving there said
    nothing (2026-09-23). The parts every row has are compared instead, only
    once the rows of one size have been tried, only for a long list, and only
    when those parts are built alike in every row: a table's row (a fighter's
    name, level and experience) is parts of different kinds, and taking it
    for a list read every fighter out on every move.
    """
    rows = [k for k in children(container) if len(children(k)) >= 2]
    widths = {len(children(k)) for k in rows}
    if len(rows) < GRID_MIN_TILES or len(widths) < 2:
        return None
    width = min(widths)
    shapes = {tuple(len(children(part)) for part in children(k)[:width]) for k in rows}
    if len(shapes) != 1:
        return None
    members = set(rows)

    def trimmed(obj):
        kids = children(obj)
        return kids[:width] if obj in members else kids

    return highlighted_row(trimmed, appearance, rows, name)


# The Home screen, reached with a Fighter ID and Home change ticket, is a grid of
# flags with no names: an "All" tab above forty tiles of three parts, the one
# the cursor is on outlined, so the picture grid rule named the tab. Each tile's
# script object holds its country as the three letter code its flag picture is
# named by: tile +0x150 is that object, and its +0xE0 a string node whose first
# word points at the characters. Found by following pointers from the tiles to
# any three capital letters; all forty matched the screenshot, OTH being the
# game's own logo first, then AFG, AGO, ALB. The flag loaders point at the
# pictures' URLs too, but one tile ahead and with gaps, so they are no use.
TILE_SCRIPT_OBJECT = 0x150
SCRIPT_COUNTRY_STRING = 0xE0
COUNTRY_OTHER = "OTH"
COUNTRY_OTHER_WORDS = "Other"
# Tiles that must resolve to a country, the selected one among them, before a
# grid counts as the flags: three capital letters could turn up by chance.
COUNTRY_CHECK_TILES = 3
# The Home screen's description line. Its region tabs can hold very few flags:
# North America has Canada and the United States and six empty places, too few
# alike for the usual grid rule, so on this screen alone a grid is any container
# with flag tiles, and the tile the cursor is on the one with every part shown.
HOME_PROMPT = "Please select your Home."
GEOCLASS_NATION = 16
GEO_ISO3 = 5
GEO_FRIENDLYNAME = 8
_country_names: dict[str, str] | None = None


def country_names() -> dict[str, str]:
    """Country names by ISO 3166 three letter code, from Windows, in its display language.

    The game's own text has no country names at all; the flags are all it shows.
    """
    global _country_names
    if _country_names is None:
        names: dict[str, str] = {}
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            geos: list[int] = []
            callback = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_long)(lambda geo: geos.append(geo) or True)
            kernel32.EnumSystemGeoID(GEOCLASS_NATION, 0, callback)
            buf = ctypes.create_unicode_buffer(256)
            for geo in geos:
                if kernel32.GetGeoInfoW(geo, GEO_ISO3, buf, len(buf), 0):
                    code = buf.value
                    if kernel32.GetGeoInfoW(geo, GEO_FRIENDLYNAME, buf, len(buf), 0):
                        names[code] = buf.value
        except (OSError, AttributeError):
            pass
        _country_names = names
    return _country_names


def country_name(code: str) -> str:
    """"Afghanistan" for AFG, "The Bahamas" for Windows's "Bahamas, The", "Other" for the game's logo."""
    if code == COUNTRY_OTHER:
        return COUNTRY_OTHER_WORDS
    name = country_names().get(code, code)
    head, comma, article = name.rpartition(", ")
    return f"{article} {head}" if comma and article.lower() == "the" else name


def tile_country(ptr, read, tile: int) -> str | None:
    """The country code a Home screen tile stands for, or None if it is not such a tile."""
    script = ptr(tile + TILE_SCRIPT_OBJECT)
    node = ptr(script + SCRIPT_COUNTRY_STRING) if script else None
    chars = ptr(node) if node else None
    raw = read(chars, 4) if chars else None
    if not raw or len(raw) < 4 or raw[3] != 0 or not raw[:3].isalpha() or not raw[:3].isupper():
        return None
    code = raw[:3].decode("ascii")
    return code if code == COUNTRY_OTHER or code in country_names() else None


def name_for_grid(grid_and_parents: list[int], items: list[TextItem],
                  reach: int = GRID_NAME_REACH) -> TextItem | None:
    """The shown text nearest a grid in the display tree, within reach."""
    best = None
    for it in items:
        if not it.shown or grid_and_parents[0] in it.chain:
            continue
        for level, obj in enumerate(it.chain):
            if obj in grid_and_parents:
                distance = level + grid_and_parents.index(obj)
                if distance <= reach and (best is None or distance < best[0]):
                    best = (distance, it)
                break
    return best[1] if best else None


# ----------------------------------------------------------------- stage select
#
# Stage select shows one stage at a time, so nothing on it is gold or otherwise
# selected, and narration that waits for a selection to move said nothing. The
# screen names itself by its conditions, each a label and value in one text:
# "Weather | Clear", "Time | 10:30", "Temperature | 77°F". The stage name is
# drawn twice beside them, and the heading twice above. Of the other texts, the
# stage is the one nearest the conditions in the display tree.

STAGE_CONDITIONS = ("Weather", "Time", "Temperature")
STAGE_CONDITION_MARK = "|"


def stage_condition(text: str) -> tuple[str, str] | None:
    """("Time", "10:30") for a stage condition's text, else None."""
    label, mark, value = text.partition(STAGE_CONDITION_MARK)
    if not mark or label.strip() not in STAGE_CONDITIONS:
        return None
    return label.strip(), value.strip()


def _tree_distance(a: tuple[int, ...], b: tuple[int, ...]) -> int | None:
    """Steps from one object up to the nearest ancestor they share, and down to the other."""
    at = {obj: level for level, obj in enumerate(b)}
    for level, obj in enumerate(a):
        if obj in at:
            return level + at[obj]
    return None


def stage_on_offer(items: list[TextItem]) -> TextItem | None:
    """The stage name on stage select, or None if this is not that screen."""
    shown = [it for it in items if it.shown]
    conditions = [it for it in shown if stage_condition(it.text)]
    if len({stage_condition(it.text)[0] for it in conditions}) < 2:
        return None
    best = None
    for it in shown:
        if stage_condition(it.text) or not it.text.strip():
            continue
        for condition in conditions:
            distance = _tree_distance(it.chain, condition.chain)
            if distance is not None and (best is None or distance < best[0]):
                best = (distance, it)
    return best[1] if best else None


def stage_details(items: list[TextItem]) -> list[str]:
    """Each stage condition as a phrase, leaving out ones not yet known.

    An unset condition shows as a question mark, and "Weather question mark" is
    worse than saying nothing. The degree sign is put in words, since a screen
    reader may say it as a symbol or not at all.
    """
    out = []
    for it in items:
        found = stage_condition(it.text) if it.shown else None
        if not found:
            continue
        label, value = found
        value = " ".join(value.replace("°", " degrees ").split())
        if value and value not in ("?", "-"):
            out.append(f"{label} {value}")
    return _unique(out)


# ------------------------------------------------------------- character select
#
# Character select's roster is pictures, and nothing memory can see marks the
# cursor on it. What follows the cursor is the fighter's name in the side
# panel, drawn once and then twice more in layers, and the other side's name
# likewise: moving through the roster in the log went CODY, ZEKU, KOLIN, URIEN,
# BLANKA, LUCIA with nothing selected. So on that screen the names are the
# selection, and a move is a name changing. The screen is recognised by its
# heading, and a name by being one of the fighters the game has.
#
# Nothing else in that screen's movie counts as selected unless it is gold.
# The cursor tags, "1P", "2P" and "CPU", sit in a holder beside the heading's,
# deeper and with more children, and while only one tag shows the pair has the
# shape of a prompt's two buttons with the tag chosen. So moves said "CPU.
# Unavailable" whenever player one's blinking tag was off, "1P" or "2P" in a
# two player match, and "CPU" after each name while picking the CPU's fighter.
# The costume and version panels that follow a pick are gold, and read as any
# menu does.

CHARACTER_SELECT_HEADING = "CHARACTER SELECT"
ROSTER_FILE = Path(__file__).resolve().parent.parent / "character_names.json"
_fighters: frozenset[str] | None = None


def fighter_names() -> frozenset[str]:
    """Every fighter's name as the game writes it, from the roster recovered from its files."""
    global _fighters
    if _fighters is None:
        try:
            data = json.loads(ROSTER_FILE.read_text(encoding="utf-8"))
            _fighters = frozenset(data["names"].values())
        except (OSError, ValueError, KeyError, AttributeError):
            _fighters = frozenset()
    return _fighters


def mark_fighters(items: list[TextItem]) -> None:
    """On character select, make the fighters' names the selection and nothing else there.

    Gold is left alone, and so is anything in another movie, such as a prompt
    drawn over the screen.
    """
    shown = [it for it in items if it.shown]
    heading = next((it for it in shown if it.text.strip() == CHARACTER_SELECT_HEADING), None)
    if heading is None:
        return
    movie = heading.chain[-1] if heading.chain else None
    names = fighter_names()
    for it in shown:
        if it.text.strip() in names:
            it.chosen = True
        elif it.chosen and it.chain and it.chain[-1] == movie:
            it.chosen, it.group, it.slot = False, 0, 0


# ---------------------------------------------------------------- match result
#
# After a Versus match the result screen gives each side a column of its own:
# the player ("PLAYER 1", "CPU"), "WIN" or "LOSE" drawn in layers, and "Wins"
# and "Win Streak", each holding its number beside it. Below, outside either
# column, are "Win Ratio" and two percentages whose positions do not say whose
# is whose: after player one won the first match of a session, "0.00%" was
# drawn left of "100.00%". So a percentage goes to the side whose wins it
# agrees with, and is left unsaid if neither assignment agrees.
#
# The columns animate in over about ten seconds before the Results Menu, the
# first thing on the screen that is really selected. A fading copy of "LOSE"
# was taken for a selection meanwhile and read out as the result when player
# one had won, so only gold counts on that screen.

RESULT_HEADING = "RESULT"
RESULT_OUTCOMES = ("WIN", "LOSE")
RESULT_VERBS = {"WIN": "wins", "LOSE": "loses"}
# Said first whichever side won and wherever it stands, at the user's request.
RESULT_PLAYER_ONE = "PLAYER 1"
RESULT_WINS = "Wins"
RESULT_STREAK = "Win Streak"
RATIO_TOLERANCE = 0.01   # the game shows two decimals
_WHOLE_NUMBER = re.compile(r"^\d+$")
_PERCENTAGE = re.compile(r"^(\d+(?:\.\d+)?)%$")


def _results_movie(shown: list[TextItem]) -> int | None:
    """The movie showing a match result, or None if this is not that screen."""
    heading = next((it for it in shown if it.text.strip() == RESULT_HEADING and it.chain), None)
    if heading is None:
        return None
    movie = heading.chain[-1]
    if not any(it.text.strip() in RESULT_OUTCOMES and it.chain and it.chain[-1] == movie for it in shown):
        return None
    return movie


def on_results(items: list[TextItem]) -> bool:
    return _results_movie([it for it in items if it.shown]) is not None


def mark_results(items: list[TextItem]) -> None:
    """On the result screen, nothing in its movie is selected unless it is gold."""
    shown = [it for it in items if it.shown]
    movie = _results_movie(shown)
    for it in shown:
        if movie is not None and it.chosen and it.chain and it.chain[-1] == movie:
            it.chosen, it.group, it.slot = False, 0, 0


def _percent_words(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def result_summary(items: list[TextItem]) -> str | None:
    """The result and both sides' records, player one first, once all of them are showing.

    "PLAYER 1 loses. Wins 2 to 1. Win streak 0 to 1. Win ratio 66.67 to 33.33 percent."
    None away from the result screen, and while its columns are still arriving.
    """
    shown = [it for it in items if it.shown]
    movie = _results_movie(shown)
    if movie is None:
        return None
    shown = [it for it in shown if it.chain and it.chain[-1] == movie]
    outcomes: dict[tuple[int, int], TextItem] = {}
    for it in shown:
        if it.text.strip() in RESULT_OUTCOMES:
            outcomes.setdefault((round(it.x), round(it.y)), it)
    sides = sorted(outcomes.values(), key=lambda it: it.x)
    if len(sides) != 2:
        return None

    def side_of(it: TextItem) -> int | None:
        """The side whose outcome is nearest in the tree; None if both are as near."""
        near = [(d, i) for i, side in enumerate(sides)
                if (d := _tree_distance(it.chain, side.chain)) is not None]
        if not near:
            return None
        best = min(near)
        return best[1] if [d for d, _i in near].count(best[0]) == 1 else None

    players: list[tuple[int, str] | None] = [None, None]
    wins: list[int | None] = [None, None]
    streaks: list[int | None] = [None, None]
    known = {RESULT_HEADING, RESULT_WINS, RESULT_STREAK, *RESULT_OUTCOMES}
    for it in shown:
        text = it.text.strip()
        if text in (RESULT_WINS, RESULT_STREAK):
            side = side_of(it)
            value = next((v.text.strip() for v in shown
                          if v is not it and len(v.chain) > 1 and len(it.chain) > 1
                          and v.chain[1] == it.chain[1] and _WHOLE_NUMBER.match(v.text.strip())), None)
            if side is not None and value is not None:
                (wins if text == RESULT_WINS else streaks)[side] = int(value)
        elif text and text not in known and not _WHOLE_NUMBER.match(text) and not _PERCENTAGE.match(text):
            side = side_of(it)
            if side is not None:
                distance = _tree_distance(it.chain, sides[side].chain)
                if players[side] is None or distance < players[side][0]:
                    players[side] = (distance, text)
    if None in players or None in wins or None in streaks:
        return None

    ratio = None
    percentages = {(round(it.x), round(it.y)): float(m[1])
                   for it in shown if (m := _PERCENTAGE.match(it.text.strip()))}
    if len(percentages) == 2:
        a, b = percentages.values()
        total = wins[0] + wins[1]
        if a == b:
            ratio = (a, b)
        elif total:
            expected = 100 * wins[0] / total
            if abs(a - expected) <= RATIO_TOLERANCE and abs(b - (100 - expected)) <= RATIO_TOLERANCE:
                ratio = (a, b)
            elif abs(b - expected) <= RATIO_TOLERANCE and abs(a - (100 - expected)) <= RATIO_TOLERANCE:
                ratio = (b, a)

    results = [side.text.strip() for side in sides]
    names = [player[1] for player in players]
    first = names.index(RESULT_PLAYER_ONE) if RESULT_PLAYER_ONE in names else 0
    second = 1 - first
    if sorted(results) == ["LOSE", "WIN"]:
        parts = [f"{names[first]} {RESULT_VERBS[results[first]]}"]
    else:
        parts = [f"{names[i]} {RESULT_VERBS.get(results[i], results[i].lower())}" for i in (first, second)]
    parts.append(f"Wins {wins[first]} to {wins[second]}")
    parts.append(f"Win streak {streaks[first]} to {streaks[second]}")
    if ratio is not None:
        parts.append(f"Win ratio {_percent_words(ratio[first])} to {_percent_words(ratio[second])} percent")
    return ". ".join(parts) + "."


# ------------------------------------------------------------------- VS screen
#
# Before each fight the VS screen shows, in one panel, both fighters' names
# (drawn once and then in layers), each side's V-Skill and V-Trigger as label
# and value ("II - BIRDIE TIME") in a holder of their own, the stage's name
# alone directly in the panel, and player one's level, LP, rank and title.
# Nothing on it is selected, so it was silent. Version select shows both
# sides' V-Skill and V-Trigger too, under its heading and with a gold row.
#
# The user asked for the opponent and their version numbers, not names, and
# the stage. The opponent is the right-hand side: player one was on the left
# in Arcade, Versus and Training alike.

ARCADE_FINAL_STAGE = "FINAL STAGE"
ARCADE_NEXT_STAGE = "NEXT STAGE"
# The card offered before a bonus stage: "BONUS STAGE", then what a perfect and
# a normal clear pay ("PERFECT" "10000", "Normal" ...), gold, and faded out
# by alpha the same way the final opponent's card is.
ARCADE_BONUS_STAGE = "BONUS STAGE"
PATH_SELECT_PROMPT = "Please select a path."
# Survival's and Trials' fighter lists show five rows of two, nine or ten names;
# this many showing in one movie is taken as such a list. See `_show_list_cursor`.
FIGHTER_LIST_MIN = 4
# Other rows or cells a list must show for its scrolled-to row, held at alpha
# zero, to count as showing (`_show_list_cursor`): four in General Story's
# chapters, more in a fighter list; as for fighters' names before, three are
# too few to call a list.
SCROLLED_LIST_ROWS = 4
# In those lists each text sits in a holder of its own under its fighter's
# cell, so texts sharing either of the first two objects above them are one cell.
CELL_DEPTH = 3
VERSUS_LABELS = ("V-Skill", "V-TRIGGER")
VERSUS_WORDS = {"V-Skill": "V-Skill", "V-TRIGGER": "V-Trigger"}
VERSION_NUMERALS = {"I": 1, "II": 2, "III": 3}
VERSION_SELECT_HEADING = "VERSION SELECT"
STRINGS_FILE = Path(__file__).resolve().parent.parent / "strings.json"
_game_strings: frozenset[str] | None = None
_game_strings_by_key: dict[str, str] | None = None


def _game_strings_map() -> dict[str, str]:
    """The game's localisation table, each key against its text."""
    global _game_strings_by_key
    if _game_strings_by_key is None:
        try:
            _game_strings_by_key = json.loads(STRINGS_FILE.read_text(encoding="utf-8"))["strings"]
        except (OSError, ValueError, KeyError, AttributeError):
            _game_strings_by_key = {}
    return _game_strings_by_key


def game_strings() -> frozenset[str]:
    """Every string the game can display, from its own localisation table."""
    global _game_strings
    if _game_strings is None:
        _game_strings = frozenset(_game_strings_map().values())
    return _game_strings


def _versus_panel(shown: list[TextItem]) -> int | None:
    """The panel holding the VS screen, or None if this is not that screen."""
    if any(it.highlighted or it.text.strip() in (CHARACTER_SELECT_HEADING, VERSION_SELECT_HEADING)
           for it in shown):
        return None
    labels = [it for it in shown if it.text.strip() in VERSUS_LABELS and it.chain]
    if sorted(it.text.strip() for it in labels) != sorted(VERSUS_LABELS * 2):
        return None
    common = set(labels[0].chain)
    for it in labels[1:]:
        common &= set(it.chain)
    return next((obj for obj in labels[0].chain if obj in common), None)


def mark_versus(items: list[TextItem]) -> None:
    """On the VS screen, nothing in its panel is selected."""
    shown = [it for it in items if it.shown]
    panel = _versus_panel(shown)
    for it in shown:
        if panel is not None and it.chosen and panel in it.chain:
            it.chosen, it.group, it.slot = False, 0, 0


# On the VS screen each side's Fighter ID sits on this row, under the fighter
# and over the title. Only online is anyone named there.
VERSUS_NAME_ROW = (880, 916)
# The main menu's own card, top right beside the version and the League
# Points. In every logged screen only the player's own Fighter ID has ever
# been drawn there, 1,930 readings of it and nobody else's, so it is where the
# mod learns whose game this is.
PLAYER_CARD_AT = (1379, 53)
PLAYER_CARD_TOLERANCE = 12


def player_card(items: list[TextItem]) -> str | None:
    """The player's own Fighter ID, when the screen shows their card."""
    for it in items:
        if (it.shown and abs(it.x - PLAYER_CARD_AT[0]) <= PLAYER_CARD_TOLERANCE
                and abs(it.y - PLAYER_CARD_AT[1]) <= PLAYER_CARD_TOLERANCE
                and chr(10) not in it.text.strip() and it.text.strip()):
            return " ".join(it.text.split())
    return None


def _versus_value(shown: list[TextItem], label: TextItem) -> str | None:
    """The version shown against one side's V-Skill or V-Trigger label."""
    return next((v.text.strip() for v in shown
                 if v is not label and len(v.chain) > 1 and len(label.chain) > 1
                 and v.chain[1] == label.chain[1] and v.text.strip()), None)


def _versus_versions(shown: list[TextItem], fighter: TextItem) -> list[str]:
    """"V-Skill 1", "V-Trigger 1" for the side this fighter is on."""
    out = []
    for name in VERSUS_LABELS:
        labels = [it for it in shown if it.text.strip() == name]
        if not labels:
            continue
        label = min(labels, key=lambda it: abs(it.x - fighter.x))
        value = _versus_value(shown, label)
        if value is None:
            continue
        numeral = value.partition(" - ")[0].strip()
        out.append(f"{VERSUS_WORDS[name]} {VERSION_NUMERALS.get(numeral, value)}")
    return out


def _versus_player(shown: list[TextItem], fighter: TextItem) -> str | None:
    """The Fighter ID on this fighter's side, or None for the CPU's.

    Arcade puts the player's own Fighter ID on that row and the word REWARD on
    the CPU's side, which was said as the opponent's name ("Opponent, REWARD,
    ABIGAIL") until anything the game itself has as text, or a bare number,
    stopped counting as one.
    """
    middle = STAGE_WIDTH / 2
    known = game_strings()
    row = [it for it in shown if VERSUS_NAME_ROW[0] <= it.y <= VERSUS_NAME_ROW[1]
           and (it.x < middle) == (fighter.x < middle) and it.text.strip()
           and it.text.strip() not in known and not it.text.strip().replace(",", "").isdigit()]
    return " ".join(row[0].text.split()) if row else None


# Versus against the CPU puts the player on the side chosen in this list, and
# nothing after it, VS screen or fight, says which: on 2026-09-28 the user
# chose CPU VS PLAYER 1 and heard their own Guile called the opponent. Each
# entry's side for the player, 0 the left.
VERSUS_SIDES = {"PLAYER 1 VS PLAYER 2": 0, "PLAYER 1 VS CPU": 0, "CPU VS PLAYER 1": 1}


def versus_side_choice(items: list[TextItem]) -> int | None:
    """The side the Versus list's selected entry puts the player on, or None away from it."""
    return next((VERSUS_SIDES[it.text.strip()] for it in items
                 if it.selected and it.text.strip() in VERSUS_SIDES), None)


def main_menu_selected(items: list[TextItem]) -> bool:
    """The main menu with one of its modes selected, where every mode but Versus starts on the left."""
    return any(it.selected and it.text.strip() in MAIN_MENU_ENTRIES for it in items)


# The fight's display names each side above its health bar: "PLAYER 1" at
# (167, 90) and "CPU" at (1834, 90), or the other way round, or "PLAYER 2".
# Across the whole memory log of 2026-09-28 and the one before it, a text at
# that height near both top corners was only ever these labels in a fight.
#
# Online the player's own bar alone is labelled, "YOU" at (167, 90), and the
# opponent's has nothing over it, so the beeps never started in the user's
# Battle Lounge matches of 2026-09-29. In that night's memory logs "YOU" on
# that row was only ever that label, through every online fight. The Battle
# Lounge's own "MENU", "STANDBY" and "SELECT" sit on the same row at x 190
# outside a fight, which is why the lone label must be "YOU".
FIGHT_LABEL_ROW = (84.0, 96.0)
FIGHT_LABEL_LEFT, FIGHT_LABEL_RIGHT = 400.0, 1520.0
ONLINE_FIGHT_LABEL = "YOU"


def fight_on_screen(items: list[TextItem]) -> bool:
    """Whether a fight's display shows, by the labels over both health bars, or "YOU" over one online."""
    row = [it for it in items if it.shown and it.text.strip()
           and FIGHT_LABEL_ROW[0] <= it.y <= FIGHT_LABEL_ROW[1]
           and not FIGHT_LABEL_LEFT <= it.x <= FIGHT_LABEL_RIGHT]
    if any(it.text.strip() == ONLINE_FIGHT_LABEL for it in row):
        return True
    return any(it.x < FIGHT_LABEL_LEFT for it in row) and any(it.x > FIGHT_LABEL_RIGHT for it in row)


def fight_running(items: list[TextItem]) -> bool:
    """Whether a fight is being played or replayed, for the fight's sounds.

    A replay shows no labels over the health bars, its players' names and
    ranks sitting lower, so `fight_on_screen` never saw one and no beep or
    counter hit sounded in replays (2026-10-04). The fighters' records play
    out as in a live fight; the replay's version line, which shows for the
    whole replay, is the sign of one.
    """
    return fight_on_screen(items) or in_replay(items)


# The fight display's name for player 1's fighter, the left-hand one: "NASH"
# with the user as Nash on the left, "RYU" with them as Necalli on the right
# against Ryu, a story soldier's "AS-M", the Fighter ID in Survival
# ("Konggster"). The part is called "player_name_right" all the same
# (2026-10-04), and taken first for the right-hand fighter, then for the side
# "YOU" stands over, it swapped the sounds each time. `fight.order_by_name`
# makes what it can of the name.
FIGHT_PLAYER_ONE_NAME = "player_name_right"


def fight_player_one(items: list[TextItem] | None) -> str | None:
    """The name the fight display gives player 1, whatever it is, or None."""
    name = next((it.text.strip() for it in items or () if it.shown and it.part == FIGHT_PLAYER_ONE_NAME), None)
    return name or None


# A story scene's hint along the foot, "Skip   Select Scene   Hide Subtitles",
# names square (X) for the game's own subtitles, and says "Show Subtitles"
# while they are hidden. Pressed a few times quickly on 2026-10-04 they were
# left hidden for four minutes, nothing was drawn, and the mod's subtitles
# went quiet with no sign why.
GAME_SUBTITLES_SHOWN = "Hide Subtitles"
GAME_SUBTITLES_HIDDEN = "Show Subtitles"


def game_subtitles(items: list[TextItem]) -> bool | None:
    """Whether the game draws a story scene's subtitles, by its hint, or None with no hint (or both)."""
    hints = {GAME_SUBTITLES_SHOWN in it.text for it in items if it.shown
             and (GAME_SUBTITLES_SHOWN in it.text or GAME_SUBTITLES_HIDDEN in it.text)}
    return hints.pop() if len(hints) == 1 else None


# A story scene's controls, from that hint: General Story's "Skip", "Select
# Scene" and "Hide Subtitles" (Start, LB, square), Character Story's "Skip",
# "History", "Hide Subtitles" and "Next Line". The user asked on 2026-10-04 to
# hear them on starting either story and on Alt R in a scene.
STORY_SKIP = "Skip"
STORY_CONTROLS = "Scene controls"


def story_scene_controls(items: list[TextItem]) -> tuple[tuple[str, ...], str] | None:
    """A story scene's controls while its hint shows: what kind of scene, and its buttons in words.

    The kind is the hint's labels but the subtitles one, which says Hide or
    Show as the game's subtitles are switched.
    """
    for it in items:
        labels = [label for _number, label in it.buttons]
        if it.shown and STORY_SKIP in labels and any("Subtitles" in label for label in labels):
            kind = tuple(label for label in labels if "Subtitles" not in label)
            return kind, button_hint_words(it)
    return None


# Story's Costume Settings list each fighter's name ("charaName", white) in a
# block with two rows, Costume and Color, each a label and its value ("Story
# Specific"); the cursor lights a row, and the name is no part of it, so
# moving said "Costume. Story Specific" for every fighter alike
# (2026-10-05). The fighter is found as the one name sharing a block with the
# lit row. Square is the hint " Revert all to Story Specific Costumes".
ROW_OWNER_PART = "charaName"
ROW_OWNER_DEPTH = 6
COSTUME_REVERT = "Revert all to Story Specific"


def row_owner(items: list[TextItem]) -> str | None:
    """The fighter named beside the lit row, when the name is no part of the selection."""
    shown = [it for it in items if it.shown]
    names = [it for it in shown if it.part == ROW_OWNER_PART and it.text.strip()]
    if not names:
        return None
    for it in shown:
        if not it.selected or it.part == ROW_OWNER_PART:
            continue
        for obj in it.chain[1:ROW_OWNER_DEPTH]:
            owners = [n for n in names if obj in n.chain]
            if len(owners) == 1 and not owners[0].selected:
                return owners[0].text.strip()
            if owners:
                break
    return None


def costume_hint(items: list[TextItem]) -> str | None:
    """Costume Settings' square button in words, "square, Revert all to Story Specific Costumes"."""
    hint = next((it for it in items if it.shown and it.buttons
                 and any(label.startswith(COSTUME_REVERT) for _n, label in it.buttons)), None)
    return button_hint_words(hint) if hint else None


def on_versus_screen(items: list[TextItem]) -> bool:
    """The VS screen before a fight, whether or not both fighters show yet."""
    return _versus_panel([it for it in items if it.shown]) is not None


def versus_my_side(items: list[TextItem], me: str | None) -> int | None:
    """Online, the side whose Fighter ID is the player's on the VS screen, or None."""
    if not me:
        return None
    shown = [it for it in items if it.shown]
    panel = _versus_panel(shown)
    if panel is None:
        return None
    names = fighter_names()
    fighters = sorted((it for it in shown if it.text.strip() in names and panel in it.chain), key=lambda it: it.x)
    if not fighters or fighters[-1].x - fighters[0].x < STAGE_WIDTH / 4:
        return None
    players = [_versus_player(shown, side) for side in (fighters[0], fighters[-1])]
    return players.index(me) if me in players else None


def versus_summary(items: list[TextItem], me: str | None = None, side: int = 0) -> str | None:
    """"Opponent, ABIGAIL, V-Skill 1, V-Trigger 1. Metro City Bay Area." on the VS screen.

    Against the CPU the side the player is not on (`side`, 0 the left, from
    `versus_side_choice`) is the opponent and is the only one named.
    Online it is not that simple: the user played a friend from the second
    player side on 2026-09-15 and heard their own fighter called the opponent.
    Nothing on the screen says which side is yours, so when both sides carry a
    Fighter ID both are said, each with whose it is.

    None away from it, and until both fighters' names show. A version whose
    value does not start with a numeral is said by name; a stage that is not
    one text alone in the panel, and a string the game has, is left out.
    """
    shown = [it for it in items if it.shown]
    panel = _versus_panel(shown)
    if panel is None:
        return None
    names = fighter_names()
    fighters = sorted((it for it in shown if it.text.strip() in names and panel in it.chain), key=lambda it: it.x)
    if not fighters or fighters[-1].x - fighters[0].x < STAGE_WIDTH / 4:
        return None
    sides = [fighters[0], fighters[-1]]
    players = [_versus_player(shown, side) for side in sides]
    if me and me in players:
        # The player's own Fighter ID is known and one side carries it, so the
        # other side is the opponent, whichever side the player is on, named
        # by their Fighter ID when they have one and the CPU has none.
        theirs = 1 - players.index(me)
        side = sides[theirs]
        named = [players[theirs]] if players[theirs] else []
        sentence = ", ".join(["Opponent"] + named + [side.text.strip()] + _versus_versions(shown, side))
    elif all(players):
        sentence = ". ".join(
            ", ".join([who, side.text.strip()] + _versus_versions(shown, side))
            for side, who in zip(sides, players))
    else:
        theirs = sides[0] if side == 1 else sides[-1]
        sentence = ", ".join([f"Opponent, {theirs.text.strip()}"] + _versus_versions(shown, theirs))
    known = game_strings()
    stages = [it.text.strip() for it in shown
              if len(it.chain) > 1 and it.chain[1] == panel and it.text.strip() in known
              and it.text.strip() not in names and it.text.strip() not in VERSUS_LABELS
              and not VERSUS_NAME_ROW[0] <= it.y <= VERSUS_NAME_ROW[1]]
    if len(set(stages)) == 1:
        sentence += f". {stages[0]}"
    return sentence + "."


# ---------------------------------------------------------------- arcade ending
#
# An Arcade run ends on artwork with a caption: a title naming the path and
# fighter ("SFI Ryu") and above nothing else a paragraph of story, both in one
# panel, and nothing else on screen. Nothing is selected, so it was silent.
# Among every logged screen only these and a moment of the main menu showed so
# little with a paragraph in it, and there the paragraph is the menu's
# description line at the foot of the screen.

ENDING_TITLE_MAX = 40
ENDING_CAPTION_MIN = 60
ENDING_REACH = 4
# The title starts with the path's game, SFI, SFII, SFIII, SFIV or SFV (and
# Alpha's, if it follows the pattern), which the user asked to leave unsaid.
ENDING_PATH = re.compile(r"^SF[IVXAZ]*\s+")
# Unlocked pictures follow, each credited alone on screen: "Special Artwork:
# BENGUS", or "SF Legacy: Street Fighter IV Artwork". The game has 57 such
# strings, all with this word in them.
ENDING_ARTWORK = "Artwork"


def ending_summary(items: list[TextItem]) -> str | None:
    """"Ryu. The young challenger Ryu stands before..." on an Arcade ending, else None.

    Or an unlocked picture's credit, the only text on screen and one of the
    game's own artwork strings: "Special Artwork: BENGUS".
    """
    shown = [it for it in items if it.shown]
    if subtitle(shown):
        return None
    if len(shown) == 1:
        credit = shown[0].text.strip()
        return credit if ENDING_ARTWORK in credit and credit in game_strings() else None
    if len(shown) != 2:
        return None
    title, caption = sorted(shown, key=lambda it: len(it.text.strip()))
    if len(title.text.strip()) > ENDING_TITLE_MAX or len(caption.text.strip()) < ENDING_CAPTION_MIN:
        return None
    if caption is footer(shown) or title.y >= caption.y:
        return None
    distance = _tree_distance(title.chain, caption.chain)
    if distance is None or distance > ENDING_REACH:
        return None
    name = ENDING_PATH.sub("", title.text.strip())
    story = " ".join(caption.text.split())
    return f"{name}. {story}" if name else story


# ---------------------------------------------------------------------- trials
#
# A trial lists its combo's steps down the left of the fight, each step drawn
# three times at one place: a top layer, white while to do and yellow (1, 0.8,
# 0, alpha 0.5) once landed, over two red layers (1, 0.4, 0.3, alpha 0.5) that
# turn (1, 0.6, 0.3) as the trial completes. Nothing is selected, but the
# prompt rule took the layers for buttons and marked some of them, and as steps
# lit and reset those marks moved, so attempts read out broken pieces of the
# list; and a step repeated in a combo was said once. The list is now said
# whole, numbered, once, and again on each restart: the game shows "Restart
# Battle" at the foot of the screen, and Try Again leaves the pause menu.
# Commands display draws most inputs as pictures with no text, so steps made
# only of pictures are missing from it; Display Move Names gives every step.

TRIAL_LAYER_TINTS = ((1.0, 0.4, 0.3, 0.5), (1.0, 0.6, 0.3, 0.5))
TRIAL_RESTART_NOTICE = "Restart Battle"
TRIAL_TRY_AGAIN = "Try Again"


def _near(tint, want) -> bool:
    return all(abs(a - b) <= TINT_TOLERANCE for a, b in zip(tint, want))


def _step_text(it: TextItem) -> str:
    return " ".join(it.text.split())


def _trial_places(shown: list[TextItem]) -> dict[tuple, list[TextItem]]:
    places: dict[tuple, list[TextItem]] = defaultdict(list)
    for it in shown:
        text = _step_text(it)
        if text:
            places[(round(it.x), round(it.y), text)].append(it)
    return {place: layers for place, layers in places.items()
            if len(layers) >= 2 and any(_near(l.tint, t) for l in layers for t in TRIAL_LAYER_TINTS)}


def trial_steps(items: list[TextItem]) -> list[str]:
    """A trial's steps in order, a repeated move as often as it comes."""
    places = _trial_places([it for it in items if it.shown])
    return [text for (_x, _y, text) in sorted(places, key=lambda p: (p[1], p[0]))]


# The shop's item lists (Stages and the rest) put "Purchased" at the end of a
# bought item's row, both texts in the 0.6 grey the interface gives what cannot
# be chosen, and the highlight bar marks both. That read "Stage: Ring of Pride.
# Unavailable. Purchased. Unavailable", or left "Purchased" out when scrolling
# brought another bought row to the same place. The user asked for "Already
# purchased" after the name instead.
PURCHASED_LABEL = "Purchased"
PURCHASED_WORDS = "Already purchased"
ROW_TOLERANCE = 10.0


def mark_purchased(items: list[TextItem]) -> None:
    """A selected row's "Purchased" label becomes a note on the item it belongs to."""
    labels = [it for it in items if it.shown and it.chosen and it.text.strip() == PURCHASED_LABEL]
    for label in labels:
        owner = next((it for it in items
                      if it.shown and it.selected and it is not label and it.x < label.x
                      and abs(it.y - label.y) <= ROW_TOLERANCE and it.text.strip() != PURCHASED_LABEL), None)
        if owner is not None:
            label.chosen = False
            owner.note = PURCHASED_WORDS


def mark_trial(items: list[TextItem]) -> None:
    """A trial's step layers are never selected."""
    shown = [it for it in items if it.shown]
    for layers in _trial_places(shown).values():
        for it in layers:
            if it.chosen:
                it.chosen, it.group, it.slot = False, 0, 0


def trial_summary(items: list[TextItem]) -> str | None:
    """"(STANDING) heavy punch (COUNTER), down, down plus punch punch, ..." while a trial's steps show.

    Steps are joined by commas without numbers, following the user's example
    of a combo; each step ends with its button, which marks where it ends.
    """
    steps = trial_steps(items)
    if not steps:
        return None
    return ", ".join(steps) + "."


def trial_restarted(before: list[TextItem], after: list[TextItem]) -> bool:
    """Whether a trial has just been restarted, so its steps are worth hearing again."""
    if not trial_steps(after):
        return False

    def notice(items):
        return any(it.shown and it.text.strip() == TRIAL_RESTART_NOTICE and not it.selected for it in items)

    if notice(after) and not notice(before):
        return True
    on_try_again = any(it.highlighted and it.text.strip() == TRIAL_TRY_AGAIN for it in before)
    return on_try_again and not any(it.shown and it.text.strip() == TRIAL_TRY_AGAIN for it in after)


# Choosing a fighter in Trials shows their trials as numbered tiles, 01 to 10,
# and beside them a panel with the fighter's name, "#03", and the combo of the
# tile the cursor is on, one step a row. Only the number was said (the user
# asked on 2026-10-04). The parts are named: "trialNo" each tile's number,
# "trial" the panel's "#03", "label" each step, all steps under the panel
# ("summary") that holds "#03". The steps arrive a read after the number, so
# the combo is said once the panel shows the tile's number and its steps.
TRIAL_TILE = "trialNo"
TRIAL_PANEL_NUMBER = "trial"
TRIAL_PANEL_STEP = "label"
TRIAL_PANEL_DEPTH = 2     # the panel above "#03": its element, then the panel
# A tile's "clearIcon" is shown once that trial is cleared: on 01 to 06 of
# Urien's, whose list said 6/10, and hidden on 07 to 10. It is the tile
# number's note, said straight after it.
TRIAL_TILE_DEPTH = 2      # the tile above its number: the number's element, then the tile
TRIAL_CLEAR_ICON = "clearIcon"
TRIAL_CLEARED = "Cleared"
TRIAL_NOT_CLEARED = "Not cleared"


def trial_preview(items: list[TextItem]) -> tuple[str, str | None] | None:
    """The trial tile the cursor is on, and "03. Cleared. Jumping Hard Punch, HADOKEN" once its combo shows.

    None off the trial list; the sentence None while the panel still shows
    another trial or its steps have yet to come.
    """
    shown = [it for it in items if it.shown]
    tile = next((it for it in shown if it.selected and it.part == TRIAL_TILE), None)
    if tile is None:
        return None
    number = tile.text.strip()
    heading = next((it for it in shown if it.part == TRIAL_PANEL_NUMBER
                    and it.text.strip().lstrip("#") == number and len(it.chain) > TRIAL_PANEL_DEPTH), None)
    if heading is None:
        return number, None
    panel = heading.chain[TRIAL_PANEL_DEPTH]
    steps = [" ".join(it.text.split()) for it in sorted(shown, key=lambda it: (round(it.y), it.x))
             if it.part == TRIAL_PANEL_STEP and panel in it.chain and it.text.strip()]
    if not steps:
        return number, None
    return number, phrase([number, tile.note, ", ".join(steps)])


# --------------------------------------------------------- pictures in text
#
# Command displays draw inputs as pictures inside the text, each in place of a
# space: "(STANDING) M  H " is medium punch, then heavy punch. Each space's
# format names the picture, "img:///Game/CommonAsset/TaggedImages/punch_m...",
# and read against a screenshot of a trial the names are plain: directions in
# numpad notation (cmd_2 down, cmd_236 quarter circle forward, cmd_214 quarter
# circle back), punch and kick for the white icons meaning any, punch_m and
# punch_h for the coloured ones, plus for the plus sign and next for the arrow
# meaning then. Directions assume facing right, as the game draws them.
#
# The wording is the user's. "then" is not said, only the comma where the arrow
# was; nor is "(STANDING)", since a button with no direction before it is
# standing already. "(CROUCH)" is said "down plus", "(JUMP)" "jump".

DIRECTION_WORDS = {"1": "down back", "2": "down", "3": "down forward", "4": "back", "5": "neutral",
                   "6": "forward", "7": "up back", "8": "up", "9": "up forward"}
MOTION_WORDS = {"236": "quarter circle forward", "214": "quarter circle back",
                "41236": "half circle forward", "63214": "half circle back",
                # Zangief's Screw Pile Driver and Borscht Dynamite: the circling arrow.
                "0": "full circle"}
STRENGTH_WORDS = {"l": "light", "m": "medium", "h": "heavy"}
JOINER_WORDS = {"plus": "plus", "next": ""}
# Pictures saying how the button before them is pressed, joined to it by a
# space: E. Honda's Hundred Hand Slap is <punch><rapid>, "punch rapidly".
MANNER_WORDS = {"rapid": "rapidly"}
# The game's own words before a button, as the user wants them said: standing
# is left out, crouch is down plus, jump stays jump.
STANCE_WORDS = (
    (re.compile(r"\(\s*STANDING\s*\)", re.IGNORECASE), ""),
    (re.compile(r"\(\s*CROUCH(ING)?\s*\)", re.IGNORECASE), "down plus"),
    (re.compile(r"\(\s*JUMP(ING)?\s*\)", re.IGNORECASE), "jump"),
)


# Pictures standing for a currency, said after the amount that follows them:
# the Current Missions notice draws "Reward: <Fight Money picture>50".
# The Message Log draws the same coin as "fm" where elsewhere it is
# "icon_FM", so a message read as "Received 500 ." (2026-09-22).
ICON_WORDS = {"icon_FM": "Fight Money", "fm": "Fight Money"}
# What the game writes after an amount it has already drawn the picture for,
# "500FM", which is dropped rather than said as "500 Fight MoneyFM".
ICON_ABBREVIATIONS = {"Fight Money": "FM"}
# Pictures that need no words: each sits beside words saying the same, as the
# EXP picture before "100 EXP" and a gem's before its name, or is a controller
# button's picture beside the hint it belongs to. Left as the game's spaces and
# not noted as wanting words.
SILENT_PICTURES = {"icon_EXP", "icon_GC", "icon_Entitlement_open", "button_a", "button_x", "button_y",
                   "button_b", "button_lb", "button_rb", "button_lt", "button_rt"}
SILENT_PICTURE_PREFIXES = ("icon_EXbattle",)


def _icon_amounts(text: str) -> str:
    """"Reward:  Fight Money 50" as "Reward: 50 Fight Money".

    An abbreviation the game writes straight after the amount is dropped,
    having just been said in full, and a space left in front of a full stop,
    where the picture was, is closed up.
    """
    for words in sorted(set(ICON_WORDS.values())):
        short = ICON_ABBREVIATIONS.get(words)
        after = rf"(?:{re.escape(short)})?" if short else ""
        text = re.sub(rf" *{re.escape(words)} *([\d,]+)" + after, rf" \1 {words}", text)
    # The picture itself left a space behind, which doubles the one beside it.
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"\s+([.,!?])", r"\1", text)


def input_words(name: str) -> str | None:
    """Words for a command picture's name, or None if it is not one known."""
    if name in JOINER_WORDS:
        return JOINER_WORDS[name]
    if name in MANNER_WORDS:
        return MANNER_WORDS[name]
    if name.startswith("cmd_"):
        digits = name[4:]
        # A charge: Guile's Sonic Boom is cmd_4c then cmd_6, "hold back,
        # forward plus punch", in the game's own word from its Icon Info page,
        # "Hold the left button".
        held = digits.endswith("c")
        if held:
            digits = digits[:-1]
        if digits in MOTION_WORDS and not held:
            return MOTION_WORDS[digits]
        if digits and all(d in DIRECTION_WORDS for d in digits):
            words = ", ".join(DIRECTION_WORDS[d] for d in digits)
            return f"hold {words}" if held else words
        return None
    button, _, strength = name.partition("_")
    if button in ("punch", "kick"):
        if not strength:
            return button
        if strength in STRENGTH_WORDS:
            return f"{STRENGTH_WORDS[strength]} {button}"
    return None


def describe_inputs(pieces: list[tuple[str, str]]) -> str:
    """A command as speech: "down, down plus punch punch", "medium punch, heavy punch".

    `pieces` are ("text", ...) and ("picture", name) in order. The letter the
    game prints before a coloured button ("M" before the medium punch) is
    dropped, since the words already say it. The notation is the user's own
    example: "heavy punch, quarter circle forward plus kick kick, down, down
    plus heavy punch", so no comma before plus, a plain button pressed twice
    is said twice, the arrow meaning then is only a comma, "(STANDING)" is
    left out, "(CROUCH)" is "down plus" and "(JUMP)" is "jump".
    """
    # Each token is [kind, words, name, count]: kind "text", "input" or "joiner".
    tokens: list[list] = []
    for kind, value in pieces:
        if kind == "text":
            tokens.append(["text", value.replace("\0", ""), None, 1])
            continue
        strength = value.partition("_")[2]
        if strength in STRENGTH_WORDS and tokens and tokens[-1][0] == "text":
            before = tokens[-1][1].rstrip()
            if before[-1:].lower() == strength and (len(before) == 1 or not before[-2].isalnum()):
                tokens[-1][1] = before[:-1]
        if value in ("punch", "kick") and tokens and tokens[-1][2] == value:
            tokens[-1][3] += 1
            continue
        tokens.append(["joiner" if value in JOINER_WORDS else "input", input_words(value), value, 1])
    out, previous, previous_name, comma = "", None, None, False
    for kind, said, name, count in tokens:
        if kind == "text":
            for pattern, words in STANCE_WORDS:
                said = pattern.sub(words, said)
        said = " ".join(said.split())
        if name == "next":
            comma = True
            continue
        if not said:
            continue
        if count > 1:
            said = " ".join([said] * count)
        # Directions one after another are separate presses, "down, down".
        # Buttons side by side are pressed together: the same one is said
        # twice, "punch punch", and different ones get plus between them,
        # "medium punch plus medium kick", in the user's words.
        both_inputs = kind == "input" and previous == "input"
        both_directions = both_inputs and name.startswith("cmd_") and (previous_name or "").startswith("cmd_")
        both_buttons = both_inputs and not name.startswith("cmd_") and not (previous_name or "cmd_").startswith("cmd_")
        if previous is None or (kind == "text" and said[0] in ",.;:!?)"):
            gap = ""
        elif name in MANNER_WORDS:
            gap = " "
        elif comma or both_directions:
            gap = ", "
        elif both_buttons and name != previous_name:
            gap = " plus "
        else:
            gap = " "
        out += gap + said
        previous, previous_name, comma = kind, name, False
    return out


# ---------------------------------------------------------------- extra battle
#
# Entering Extra Battle opens one event's panel beside BEGIN BATTLE, the only
# thing selected: its title, START and DEADLINE with the time remaining,
# REWARD (a picture), PARTICIPATION FEE (FM) and NO. OF REMAINING PLAYS with
# their values on the same line, a description whose paragraphs begin with a
# heading line ("Difficulty", "Easy"; "Clear Reward", "\"Forest\" Gem, 100
# EXP"), and "Clear Conditions: Win the battle!". Only BEGIN BATTLE was said.
# Arriving now says the title, difficulty and clear conditions first; the read
# key says the rest.
#
# The bumpers move between the events on offer, which swaps the panel's
# contents and leaves the selection on BEGIN BATTLE, so none of them was said
# while the user moved through four of them on 2026-09-15. The narrator names
# a new event there by its title; see `Narrator.step`.

EXTRA_BATTLE_LABELS = ("PARTICIPATION FEE (FM)", "NO. OF REMAINING PLAYS")
EXTRA_BATTLE_BUTTON = "BEGIN BATTLE"
# Said on arriving after the title, in the panel's order; the user asked for
# the deadline and fee alongside difficulty and clear conditions.
EXTRA_BATTLE_BRIEF = ("DEADLINE", "PARTICIPATION FEE", "Difficulty", "Clear Conditions")
EXTRA_BATTLE_DEADLINE = "DEADLINE"
HEADING_MAX = 40


def _extra_battle_panel(shown: list[TextItem]) -> int | None:
    labels = [it for it in shown if it.text.strip() in EXTRA_BATTLE_LABELS and it.chain]
    if len({it.text.strip() for it in labels}) != len(EXTRA_BATTLE_LABELS):
        return None
    common = set(labels[0].chain)
    for it in labels[1:]:
        common &= set(it.chain)
    return next((obj for obj in labels[0].chain[1:] if obj in common), None)


def _paragraph_sentences(text: str) -> list[str]:
    """A description's paragraphs as sentences, a heading line joined to what follows it."""
    out = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        head = lines[0]
        if len(lines) > 1 and len(head) <= HEADING_MAX and ":" not in head and head[-1] not in ".!?)":
            out.append(f"{head}: {', '.join(lines[1:])}")
        else:
            out.extend(lines)
    return out


def extra_battle_brief(sentences: list[str]) -> list[str]:
    """The arriving form of a panel already read: title, deadline, fee, difficulty, conditions."""
    wanted = [sentences[0]] if sentences else []
    wanted += [s for s in sentences[1:] if s.startswith(EXTRA_BATTLE_BRIEF)]
    return wanted


def extra_battle_details(items: list[TextItem], brief: bool = False) -> list[str]:
    """An Extra Battle event's panel as sentences, in reading order; `brief` for arriving.

    Brief is the title, deadline, fee, difficulty and clear conditions. A
    label with no text beside it, REWARD whose reward is a picture, is left out.
    """
    shown = [it for it in items if it.shown]
    panel = _extra_battle_panel(shown)
    if panel is None:
        return []
    inside = [it for it in shown if panel in it.chain and it.text.strip()]
    rows: dict[int, list[TextItem]] = defaultdict(list)
    for it in inside:
        rows[round(it.y)].append(it)
    sentences = []
    for y in sorted(rows):
        row = sorted(rows[y], key=lambda it: it.x)
        if len(row) == 1 and "\n" in row[0].text:
            sentences += _paragraph_sentences(row[0].text)
        elif len(row) > 1:
            sentences.append(f"{row[0].text.strip()}: {' '.join(it.text.strip() for it in row[1:])}")
        elif not sentences or ":" in row[0].text or len(row[0].text.strip()) > HEADING_MAX:
            sentences.append(" ".join(row[0].text.split()))
    return extra_battle_brief(sentences) if brief else sentences


# -------------------------------------------------------------------- missions
#
# Challenges' Missions page lists each mission as a row: what to do, START and
# DEADLINE each with a date, the time left, Reward with an amount beside the
# Fight Money picture, and progress such as "0/10". The cursor's row was read
# as its texts in columns, labels before values, and the amount was a bare
# number: "Perform a normal throw 10 time(s)! START. DEADLINE. Reward. Oct 4,
# 2026, 9:00:00 PM. 50. ( 4:03 remaining). 0/10" (2026-10-04). The user asked
# for the amount to say what it is. Each part is held by an element the
# interface names, "target_title", "progress", "reward" and so on, which is
# what the sentence is built from. That a mission's reward is Fight Money is
# the Message Log's word: "Clear Trials #01-#05 consecutively! CLEAR! Reward:
# 500 Fight Money".

FIGHT_MONEY = "Fight Money"
# Numbers whose meaning the screen gives only as a picture beside them, by the
# name of the element holding them: the header's Fight Money total, and a shop
# item's price, which shows only on what you do not own; what is sold for real
# money (the stage Ring of Justice) shows no price in the game at all.
AMOUNT_WORDS = {"moneyLabelElement": FIGHT_MONEY, "moneyNameElement": FIGHT_MONEY,
                # A purchase prompt's price and balances, the price beside the
                # Fight Money picture and the balance the header's total.
                "valueMoneyNameElement": FIGHT_MONEY, "haveMoneyNameElement": FIGHT_MONEY,
                "balanceMoneyNameElement": FIGHT_MONEY}
MISSION_TITLE = "target_title"
MISSION_PROGRESS = "progress"
MISSION_REWARD = "reward"
MISSION_START = "start_date"
MISSION_DEADLINE = "end_date"
MISSION_LEFT = "remain_date"
# The mission row holding a text: its element, then the row.
MISSION_ROW_DEPTH = 2
_BARE_AMOUNT = re.compile(r"[\d,]+")


def _row_of(it: TextItem) -> int | None:
    return it.chain[MISSION_ROW_DEPTH] if len(it.chain) > MISSION_ROW_DEPTH else None


def name_amounts(items: list[TextItem]) -> None:
    """Put a word after each number whose element says what it counts: "128690 Fight Money"."""
    missions = {_row_of(it) for it in items if it.part == MISSION_TITLE} - {None}
    # A purchase prompt counts Fight Money under "Price", and Fortune Tickets
    # under "Fortune Tickets", "Owned" and "Amount Owned after Purchase" once
    # its tickets button is chosen (10, 15 and 5 on 2026-10-04).
    price = next((it for it in items if it.part == PURCHASE_ROWS[0][0]), None)
    in_tickets = price is not None and price.text.strip() != PURCHASE_PRICE
    for it in items:
        words = AMOUNT_WORDS.get(it.part)
        if in_tickets and it.part in PURCHASE_AMOUNTS:
            words = None
        if words is None and it.part == MISSION_REWARD and _row_of(it) in missions:
            words = FIGHT_MONEY
        if words and _BARE_AMOUNT.fullmatch(it.text.strip()):
            it.text = f"{it.text.strip()} {words}"
        elif words and it.text.strip() == OFFLINE_AMOUNT:
            it.text = f"{words} {OFFLINE_WORDS}"


# The main menu's Login icon is named LOGIN whether or not you are logged in,
# and the user took it for a sign they still had to (2026-10-04). Offline the
# header's Fight Money total reads "---" (and Fight Request is hidden, the
# online modes drawn dimmer); logged in it is a number. Seen by going offline
# from the main menu that day.
LOGIN_ENTRY = "LOGIN"
LOGGED_IN_WORDS = "Logged in"
LOGGED_OUT_WORDS = "Login. Not logged in"
OFFLINE_AMOUNT = "---"
OFFLINE_WORDS = "unavailable offline"   # "Fight Money unavailable offline" for the header's "---"


def logged_in(items: list[TextItem]) -> bool | None:
    """Whether the player is logged in, by the header's Fight Money total; None with no header."""
    money = next((it for it in items if it.shown and it.part == "moneyLabelElement"), None)
    if money is None:
        return None
    words = money.text.split()
    if words and _BARE_AMOUNT.fullmatch(words[0]):
        return True
    return False if money.text.strip() == OFFLINE_AMOUNT or money.text.endswith(OFFLINE_WORDS) else None


def name_login(texts: list[str], items: list[TextItem]) -> list[str]:
    """The Login icon's name as whether you are logged in: "Logged in", "Login. Not logged in"."""
    if not any(t.strip() == LOGIN_ENTRY for t in texts):
        return texts
    state = logged_in(items)
    if state is None:
        return texts
    words = LOGGED_IN_WORDS if state else LOGGED_OUT_WORDS
    return [words if t.strip() == LOGIN_ENTRY else t for t in texts]


def mission_row(items: list[TextItem]) -> int | None:
    """The row of the mission the cursor is on, or None off the Missions page."""
    title = next((it for it in items if it.shown and it.selected and it.part == MISSION_TITLE), None)
    return _row_of(title) if title else None


def _mission_parts(items: list[TextItem]) -> dict[str, str] | None:
    """The cursor's mission row, each part's text by its element's name, or None."""
    row = mission_row(items)
    if row is None:
        return None
    parts = {}
    for it in items:
        if it.shown and _row_of(it) == row and it.part and it.text.strip():
            parts.setdefault(it.part, " ".join(it.text.split()))
    return parts


def mission_entry(items: list[TextItem], brief: bool = True) -> list[str]:
    """The mission the cursor is on as sentences, or nothing off the Missions page.

    Brief, said as the cursor lands: what to do, progress, reward and time
    left. In full, for the read key: the deadline with the time left, and
    when it started.
    """
    parts = _mission_parts(items)
    if not parts:
        return []
    out = [_counted(parts[MISSION_TITLE])]
    progress = re.fullmatch(r"(\d+)\s*/\s*(\d+)", parts.get(MISSION_PROGRESS, ""))
    if progress:
        out.append(f"Progress {progress[1]} of {progress[2]}")
    if parts.get(MISSION_REWARD):
        out.append(f"Reward {parts[MISSION_REWARD]}")
    # Worded as the notices after logging in word it: "3 hours 46 minutes
    # remaining, deadline October 4, 2026, 9:00 PM".
    left = _time_left(parts[MISSION_LEFT].strip("() ")) if parts.get(MISSION_LEFT) else ""
    if brief:
        return out + ([left] if left else [])
    if parts.get(MISSION_DEADLINE):
        out.append(", ".join(filter(None, [left, f"deadline {_spoken_date(parts[MISSION_DEADLINE])}"])))
    elif left:
        out.append(left)
    if parts.get(MISSION_START):
        out.append(f"Started {_spoken_date(parts[MISSION_START])}")
    return out


def mission_texts(items: list[TextItem]) -> set[str]:
    """Every text in the cursor's mission row, to leave out of what a move says."""
    row = mission_row(items)
    if row is None:
        return set()
    return {" ".join(it.text.split()) for it in items if it.shown and _row_of(it) == row}


# -------------------------------------------------------------------- survival
#
# Survival puts a Battle Supplement screen between fights. Its list of
# supplements, each with what it costs in score, reads as any menu does, and
# either side of it sits a panel nothing said: on the left the score there is
# to spend, the supplement selected with its cost and what that leaves, the
# battle items already bought and the parameter increase they add; on the
# right the fight just won, its TIME and the score it earned, with "Next Stage
# 2" and "CPU Level 2" naming what comes next. So the screen gets a sentence
# of its own through `screen_summary`, said once as it arrives, and the read
# key gives the left panel through `survival_details`. Read live from the
# user's run on 2026-09-15, stage 1 of an Easy run.

SURVIVAL_HEADING = "BATTLE SUPPLEMENT"
# The screen after it, where the items bought are chosen for the fight:
# "Grapes. x2", "Kanzuki-ryu Scroll. x1". What each one does is in the
# description line, which the user asked to hear without pressing the read
# key, a moment behind the name (see `Narrator.step`).
SURVIVAL_ITEMS_HEADING = "Battle Items"
SURVIVAL_TIPS_HEADING = "SURVIVAL MODE TIPS"
SURVIVAL_NEXT_STAGE = "Next Stage"
SURVIVAL_CPU_LEVEL = "CPU Level"
SURVIVAL_SCORE = "SCORE"
SURVIVAL_SELECTED = "Selected Supplement"
SURVIVAL_ITEMS = "Selected Battle Items"
SURVIVAL_PARAMETER = "Parameter Increase"
# The left panel holds the score there is to spend; the right one's SCORE is
# what the fight earned, and the summary says that one as the fight's score.
SURVIVAL_PANEL_X = 600
SURVIVAL_ROW_HEIGHT = 6
# The parameter increase sits a row under its label and comes and goes as the
# panel animates; without this the description line at the foot was read as it.
_SURVIVAL_AMOUNT = re.compile(r"^[+-]?[\d,]+%?$")
# A fight's time, hours:minutes'seconds''thousandths, and the score it earned.
_SURVIVAL_TIME = re.compile(r"^(\d+):(\d\d)'(\d\d)''(\d+)$")
_SURVIVAL_EARNED = re.compile(r"^\+\s*([\d,]+)$")


def _survival_time_words(m) -> str:
    hours, minutes, seconds, fraction = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
    out = []
    if hours:
        out.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes:
        out.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    out.append(f"{seconds}.{fraction} seconds")
    return " ".join(out)


def _survival_number(shown: list[TextItem], label: str) -> int | None:
    """The number in "Next Stage 2" and "CPU Level 2"."""
    for it in shown:
        text = " ".join(it.text.split())
        if text.startswith(label) and text[len(label):].strip().isdigit():
            return int(text[len(label):].strip())
    return None


def _survival_rows(shown: list[TextItem]) -> list[list[str]]:
    """The left panel's lines, each row's texts in order across."""
    left = sorted((it for it in shown if it.x < SURVIVAL_PANEL_X and it.y < FOOTER_TOP),
                  key=lambda it: (it.y, it.x))
    rows: list[list[TextItem]] = []
    for it in left:
        if rows and it.y - rows[-1][0].y <= SURVIVAL_ROW_HEIGHT:
            rows[-1].append(it)
        else:
            rows.append([it])
    return [[" ".join(it.text.split()) for it in row] for row in rows]


def on_survival_supplements(items: list[TextItem]) -> bool:
    return any(it.shown and it.text.strip() == SURVIVAL_HEADING for it in items)


def survival_tips(items: list[TextItem]) -> bool:
    """Survival's tips screen, shown as a run begins and before each stage."""
    return any(it.shown and it.text.strip() == SURVIVAL_TIPS_HEADING for it in items)


def on_battle_items(items: list[TextItem]) -> bool:
    """Survival's Battle Items screen, which follows the supplement one.

    Its heading with "Selected Battle Items" beside it: the Gallery's Good Luck
    Charms list has a "Battle Items" entry too, and taken for this screen it
    said the Gallery's description line a second after every move there
    (2026-10-05).
    """
    texts = {it.text.strip() for it in items if it.shown}
    return SURVIVAL_ITEMS_HEADING in texts and SURVIVAL_ITEMS in texts


def survival_summary(items: list[TextItem], health: str | None = None) -> str | None:
    """"Stage 1 cleared. Health 62 percent. Time 31.616 seconds. Score 13900. Next stage 2."

    None away from the screen, and until every part of it is showing, so the
    sentence is said once and whole rather than growing as the panel arrives.
    `health` is the run's own health, read from memory by the caller
    (`memory_narration.SurvivalHealth`): health carries from stage to stage in Survival,
    so the user asked to hear it before choosing whether to buy a recovery.
    """
    shown = [it for it in items if it.shown]
    if not any(it.text.strip() == SURVIVAL_HEADING for it in shown):
        return None
    took = next((m for it in shown if (m := _SURVIVAL_TIME.fullmatch(it.text.strip()))), None)
    earned = next((m.group(1) for it in shown if (m := _SURVIVAL_EARNED.fullmatch(it.text.strip()))), None)
    stage = _survival_number(shown, SURVIVAL_NEXT_STAGE)
    level = _survival_number(shown, SURVIVAL_CPU_LEVEL)
    if took is None or earned is None or stage is None or level is None:
        return None
    parts = [f"Stage {stage - 1} cleared"] if stage > 1 else []
    if health:
        parts.append(health)
    # Two scores on one screen: what the stage earned, in the panel with the
    # fight's time, and the running total in the panel with the supplements,
    # which is also what there is to spend. The user asked which was which,
    # so each is said as what it is.
    parts += [f"Time {_survival_time_words(took)}", f"Score for the stage {earned}",
              f"Next stage {stage}", f"CPU level {level}"]
    return phrase(parts)


def survival_details(items: list[TextItem]) -> list[str]:
    """The left panel for the read key: what there is to spend, on what, and what it leaves."""
    if not on_survival_supplements(items):
        return []
    rows = _survival_rows([it for it in items if it.shown])
    first = [row[0] for row in rows]
    out = []
    if SURVIVAL_SCORE in first:
        at = first.index(SURVIVAL_SCORE)
        if len(rows[at]) > 1:
            out.append(f"Total score {rows[at][1]}, to spend")
        # Under the score, the supplement selected with its cost, and under
        # that alone what buying it would leave.
        if at + 1 < len(rows):
            spend = rows[at + 1]
            out.append(f"{SURVIVAL_SELECTED}: {spend[0]}" + (f", costing {spend[1]}" if len(spend) > 1 else ""))
        if at + 2 < len(rows) and len(rows[at + 2]) == 1 and rows[at + 2][0].replace(",", "").isdigit():
            out.append(f"Score left {rows[at + 2][0]}")
    if SURVIVAL_ITEMS in first:
        at = first.index(SURVIVAL_ITEMS)
        end = first.index(SURVIVAL_PARAMETER) if SURVIVAL_PARAMETER in first else len(rows)
        bought = [" ".join(row) for row in rows[at + 1:end]]
        out.append(f"{SURVIVAL_ITEMS}: " + (", ".join(bought) if bought else "none"))
    if SURVIVAL_PARAMETER in first:
        at = first.index(SURVIVAL_PARAMETER)
        value = rows[at][1] if len(rows[at]) > 1 else (" ".join(rows[at + 1]) if at + 1 < len(rows) else "")
        if value and _SURVIVAL_AMOUNT.fullmatch(value):
            out.append(f"{SURVIVAL_PARAMETER} {value}")
    return out


# A Survival run's result screen, won or lost. Read live on 2026-09-15 from a
# run the user lost on purpose at stage 7. Down the left, each label with its
# value under it: SURVIVAL, the difficulty, the player, STAGES CLEARED "6",
# CLEAR TIME "-:--'--''---" when the run was not finished, SCORE "69014" with
# "NEW" over it for a record. Down the right, Match History: every opponent
# fought with the time it took, which is the only place Survival names them.
# "Press any button" waits at the foot, and a screen silently waiting for a
# button sounds to the user like nothing happening, so it is said.

SURVIVAL_RESULT_MODE = "SURVIVAL"
SURVIVAL_STAGES = "STAGES CLEARED"
SURVIVAL_CLEAR_TIME = "CLEAR TIME"
SURVIVAL_SCORE_LABEL = "SCORE"
SURVIVAL_NEW_RECORD = "NEW"
SURVIVAL_HISTORY = "Match History"
SURVIVAL_PRESS = "Press any button"
# The left column holds the labels and their values; the history is over here.
SURVIVAL_RESULT_LEFT = 700
SURVIVAL_HISTORY_LEFT = 1400
SURVIVAL_VALUE_BELOW = 60    # how far under its label a value sits
SURVIVAL_HISTORY_ROW = 8     # how far apart a name and its time can be


def _under(shown: list[TextItem], label: str) -> list[TextItem]:
    """The values under a label in the result screen's left column."""
    anchor = next((it for it in shown if it.text.strip() == label and it.x < SURVIVAL_RESULT_LEFT), None)
    if anchor is None:
        return []
    return sorted((it for it in shown
                   if it.x < SURVIVAL_RESULT_LEFT and 0 < it.y - anchor.y <= SURVIVAL_VALUE_BELOW),
                  key=lambda it: it.y)


def _time_or_none(text: str) -> str | None:
    """A time as words, or None for the dashes shown when a run was not finished."""
    m = _SURVIVAL_TIME.fullmatch(text.strip())
    return _survival_time_words(m) if m else None


def on_survival_result(items: list[TextItem]) -> bool:
    """The screen a Survival run ends on, whether it was finished or lost."""
    shown = {it.text.strip() for it in items if it.shown}
    return SURVIVAL_RESULT_MODE in shown and SURVIVAL_STAGES in shown and RESULT_HEADING in shown


def survival_match_history(items: list[TextItem]) -> list[str]:
    """Every opponent of the run with the time that fight took, in order."""
    shown = [it for it in items if it.shown and it.x >= SURVIVAL_HISTORY_LEFT]
    names = [it for it in shown if _time_or_none(it.text) is None and it.text.strip()
             and it.text.strip() != SURVIVAL_HISTORY.strip()]
    out = []
    for name in sorted(names, key=lambda it: it.y):
        beside = [it for it in shown if abs(it.y - name.y) <= SURVIVAL_HISTORY_ROW
                  and _time_or_none(it.text) is not None]
        if beside:
            out.append(f"{name.text.strip()} {_time_or_none(beside[0].text)}")
    return out


def survival_result(items: list[TextItem], brief: bool = False) -> list[str]:
    """A run's result: how far it got, how long it took, what it scored.

    Brief for arriving, which is everything but the match history; the read
    key gives that, since seven fights is a long thing to hear unasked.
    Nothing until the screen is whole, so it is said once rather than growing.
    """
    if not on_survival_result(items):
        return []
    shown = [it for it in items if it.shown]
    stages = _under(shown, SURVIVAL_STAGES)
    score = _under(shown, SURVIVAL_SCORE_LABEL)
    if not stages or not score:
        return []
    difficulty = _under(shown, SURVIVAL_RESULT_MODE)
    out = [f"Survival result, {difficulty[0].text.strip()}" if difficulty else "Survival result"]
    out.append(f"Stages cleared {stages[0].text.strip()}")
    cleared = next((_time_or_none(it.text) for it in _under(shown, SURVIVAL_CLEAR_TIME)), None)
    if cleared:
        out.append(f"Clear time {cleared}")
    numbers = [it.text.strip() for it in score if it.text.strip() != SURVIVAL_NEW_RECORD]
    record = any(it.text.strip() == SURVIVAL_NEW_RECORD for it in score)
    if numbers:
        out.append(f"Score {numbers[0]}" + (", a new record" if record else ""))
    if not brief:
        out += survival_match_history(items)
    if any(it.text.strip().startswith(SURVIVAL_PRESS) for it in shown):
        out.append(SURVIVAL_PRESS)
    return out


def survival_result_summary(items: list[TextItem]) -> str | None:
    said = survival_result(items, brief=True)
    return phrase(said) if said else None


# ------------------------------------------------------- naming a picture entry
#
# CFN's menu is pictures: its entries carry no text at all, and the only thing
# that changes as the cursor moves is the description line, so the mod read
# out what an entry does without ever saying which entry it was (2026-09-22).
# The game's own text holds both, one after the other: "Blacklist" at
# KW/ID_SYS_CFN_Menu_1006 and "View and manage blacklisted players..." at
# _1007, and the same pairing runs through the CFN menu, Favorites, Replays,
# Rival Search, Ranking and Tournament. So a description can be turned back
# into the name of the entry it belongs to.

TITLE_MAX = 40            # longer than this is prose, not a name
# What a setting is set to is never the name of an entry, however the keys
# happen to fall: "OFF" sat above a description of sponsored content.
TITLE_NEVER = {"on", "off", "yes", "no", "auto", "none", "all", "default"}
_NUMBERED_KEY = re.compile(r"^(.*?)(\d+)$")
_description_titles: dict[str, str] | None = None


def _title_index() -> dict[str, str]:
    """Each description in the game's text against the name it sits under."""
    global _description_titles
    if _description_titles is None:
        _description_titles = {}
        strings = _game_strings_map()
        for key, value in strings.items():
            found = _NUMBERED_KEY.match(key)
            if found is None or not value.strip():
                continue
            stem, number = found.group(1), found.group(2)
            title = (strings.get(f"{stem}{int(number) - 1:0{len(number)}d}") or "").strip()
            description = " ".join(value.split())
            # A name is short, one line and not a sentence; what it names is a
            # sentence, and longer than the name itself.
            if not (title and len(title) <= TITLE_MAX and "\n" not in title and not title.endswith(".")):
                continue
            if title.lower() in TITLE_NEVER or not any(c.isalpha() for c in title):
                continue
            if not description.endswith(".") or len(description) <= len(title):
                continue
            title = " ".join(title.split())
            # Two names claiming one description is a pairing not to be
            # trusted, so it is dropped rather than guessed between.
            _description_titles[description] = title if _description_titles.get(description, title) == title else ""
    return _description_titles


def entry_title(description: str) -> str | None:
    """The name of the entry a description line belongs to, or None."""
    return _title_index().get(" ".join(description.split())) or None


# ------------------------------------------------------------------ message log
#
# The Message Log lists what the game has told the player, newest first, each
# row a single text of two lines: "[Sep 16, 2026, 11:57:48 PM]" and then the
# message. Nothing on it is gold and no layer switches on, and the row the
# cursor is on is marked only by its text sitting inside an extra container,
# one step deeper in the tree than every other row's. So nothing counted as
# selected and the screen said nothing but its description line (2026-09-22).
# Moving says the message; Alt R adds when it arrived.

MESSAGE_LOG_COLUMN = (300, 340)
MESSAGE_LOG_MIN_ROWS = 3
_MESSAGE_ENTRY = re.compile(r"^\[([^\]]+)\]\s*(.*)$", re.S)


def message_log_rows(items: list[TextItem]) -> list[TextItem]:
    """The messages listed, newest first, or nothing off that screen."""
    rows = [it for it in items
            if it.shown and MESSAGE_LOG_COLUMN[0] <= it.x <= MESSAGE_LOG_COLUMN[1]
            and _MESSAGE_ENTRY.match(it.text.strip())]
    return sorted(rows, key=lambda it: it.y) if len(rows) >= MESSAGE_LOG_MIN_ROWS else []


def mark_message_log(items: list[TextItem]) -> None:
    """Mark the message the cursor is on, which sits one step deeper than the rest."""
    rows = message_log_rows(items)
    if not rows:
        return
    depths = [len(it.chain) for it in rows]
    deepest = max(depths)
    # One row deeper than its neighbours is the cursor; all alike is a list
    # arriving or leaving, where marking anything would be a guess.
    if depths.count(deepest) != 1 or deepest - 1 not in depths:
        return
    for it in rows:
        if len(it.chain) == deepest:
            it.chosen = True


def message_log_entry(items: list[TextItem]) -> tuple[str, str] | None:
    """(what it says, when it arrived) for the message the cursor is on."""
    row = next((it for it in message_log_rows(items) if it.selected), None)
    if row is None:
        return None
    found = _MESSAGE_ENTRY.match(row.text.strip())
    if found is None:
        return None
    return " ".join(found.group(2).split()), _spoken_date(found.group(1).strip())


# CFN's timeline (heavy punch in the CFN menu): what the players you follow
# have done, each entry a date, the player and what happened, one under
# another. Every entry has a frame and a background; they are wholly
# transparent but on the entry the cursor is on, which `highlighted_row` now
# counts, and nothing was said before (2026-09-23). Moving says who and what;
# Alt R adds when, as the Message Log does.
TIMELINE_DATE = re.compile(r"^[A-Z][a-z]{2} \d{1,2}, \d{4}, \d{1,2}:\d\d:\d\d [AP]M$")


def timeline_entry(items: list[TextItem]) -> tuple[str, str, str, frozenset] | None:
    """(the date as drawn, who and what, the date as said, the entry's texts) for the
    timeline entry the cursor is on."""
    # A mission's row holds dates too, and read as an entry here it came out
    # as labels then values, its start date taken for the entry's date.
    if mission_row(items) is not None:
        return None
    lit = [it for it in items if it.shown and it.selected and it.row]
    for it in lit:
        if TIMELINE_DATE.match(it.text.strip()):
            rest = [o for o in left_to_right_rows([o for o in lit if o.row == it.row]) if o is not it]
            if rest:
                texts = frozenset(" ".join(o.text.split()) for o in rest) | {it.text.strip()}
                return (it.text.strip(), phrase([" ".join(o.text.split()) for o in rest]),
                        _spoken_date(it.text.strip()), texts)
    return None


# A replay (CFN, Replays) draws its controls along the foot of the screen as
# button pictures, each before what it does: "<picture> Previous Scene
# <picture> Change Playback Speed <picture> Pause". The pictures were silent,
# as in every controller hint, so the line said what the buttons do and not
# which buttons (2026-09-23). Now said with each button named in the chosen
# style (Alt B), when it appears and on Alt R.
REPLAY_CONTROLS_MARK = "Playback"
# The version a replay was recorded in, "Ver. 07.002", drawn at the top for the
# whole replay and its pause menu, where the controls last five seconds: what
# lets Alt R give the controls last seen at any point in the replay.
REPLAY_VERSION = re.compile(r"^Ver\. \d")
REPLAY_VERSION_AT = (960.0, 174.0)


def in_replay(items: list[TextItem]) -> bool:
    return any(it.shown and _at(it, REPLAY_VERSION_AT) and REPLAY_VERSION.match(it.text.strip()) for it in items)


def button_hint_words(it: TextItem) -> str:
    """"L2, Previous Scene. L1 or R1, Change Playback Speed. triangle, Pause" for a hint's buttons.

    Buttons drawn side by side share the words after the last of them: the
    replay's speed is changed with either bumper, one each way.
    """
    said, waiting = [], []
    for number, label in it.buttons:
        waiting.append(buttons.name(number))
        if label:
            said.append(f"{' or '.join(waiting)}, {label}")
            waiting = []
    if waiting:
        said.append(" or ".join(waiting))
    return phrase(said)


# A field holding one controller button's picture and nothing else, as
# Fight Request's Start beside "Fight Request OFF": its paragraph is the
# picture and the terminator. Its words sit under the same holder, two up.
LONE_PICTURE_SIZE = 2
LONE_PICTURE_HOLDER = 2


def button_hints(items: list[TextItem]) -> list[str]:
    """Every button hint on screen in words, top to bottom: "square, Fighter Profile".

    The user asked on 2026-10-05 for a key saying what the buttons do on any
    screen, the hints being pictures the narration never says.
    """
    out: list[str] = []
    for it in sorted((it for it in items if it.shown and it.buttons), key=lambda it: (round(it.y), it.x)):
        words = button_hint_words(it)
        if words and words not in out:
            out.append(words)
    return out


def replay_controls(items: list[TextItem]) -> tuple[str, str] | None:
    """(the line as drawn, its buttons in words) while a replay's controls show."""
    for it in items:
        if it.shown and it.buttons and any(REPLAY_CONTROLS_MARK in label for _number, label in it.buttons):
            return " ".join(it.text.split()), button_hint_words(it)
    return None


# ----------------------------------------------------------------- tournaments
#
# CFN's Tournament tab lists tournaments, each row its name gold under the
# cursor, its status ("Over"), Registration Period and Tournament Period with
# their dates, Max No. of Players and Entered with their counts, "(Full)",
# then "[Precondition]" over three conditions and "[Rule Settings]" over three
# rules. Every part is named ("tournamentNameLabelElement", "entryNum",
# "rule1LabelElement" and so on). A move said the row's gold texts in screen
# order with "Not ticked" after three of them, the checklist rule finding a
# box-like part beside each (2026-10-04). Triangle, "View Tournament
# Details", opens a panel over the list, "garnetmiki CUP Details": a header of
# Tournament Name, Host and the two periods, then a list of label and value
# rows ("labelLeft", "labelRight") under "[Precondition]", "[Rule Settings]"
# and "[Available Stages]". Nothing in it is selected, so it was silent.
TOURNAMENT_NAME = "tournamentNameLabelElement"
TOURNAMENT_STATUS = "tournamentStatusLabelElement"
TOURNAMENT_PERIODS = (("applicationPeriodLabelElement", "applicationPeriodDateTimeLabelElement"),
                      ("startLabelElement", "startDateTimeLabelElement"))
TOURNAMENT_MAX = ("entryMaxNum", "entryMaxNumLabelElement")
TOURNAMENT_ENTERED = ("entryNum", "entryNumLabelElement")
TOURNAMENT_FULL = "entryEndLabelElement"
TOURNAMENT_PRECONDITION = "entryCondition"
TOURNAMENT_CONDITIONS = (("entryCondition1", "entryConditionLabel1"),
                         ("entryCondition2", "entryConditionLabel2"),
                         ("entryCondition3", "entryConditionLabel3"))
TOURNAMENT_RULE_HEADING = "ruleLabelElement"
TOURNAMENT_RULES = ("rule1LabelElement", "rule2LabelElement", "rule3LabelElement")
TOURNAMENT_ROW_PARTS = frozenset(
    [TOURNAMENT_NAME, TOURNAMENT_STATUS, TOURNAMENT_FULL, TOURNAMENT_PRECONDITION, TOURNAMENT_RULE_HEADING,
     *TOURNAMENT_MAX, *TOURNAMENT_ENTERED, *TOURNAMENT_RULES]
    + [part for pair in TOURNAMENT_PERIODS + TOURNAMENT_CONDITIONS for part in pair])
TOURNAMENT_ROW_DEPTH = 2          # a row text's element, then the row
# The details panel: its Host label, and the panel four above that label's field.
TOURNAMENT_HOST = "ownerElement"
TOURNAMENT_PANEL_DEPTH = 4
TOURNAMENT_NAME_LABEL = "tournamentNameElement"
TOURNAMENT_DETAILS_ROW = 6        # a label and its value sit this close in y


def _tournament_row_of(it: TextItem) -> int | None:
    return it.chain[TOURNAMENT_ROW_DEPTH] if len(it.chain) > TOURNAMENT_ROW_DEPTH else None


def tournament_row(items: list[TextItem]) -> int | None:
    """The row of the tournament the cursor is on, or None off the Tournament tab."""
    name = next((it for it in items if it.shown and it.highlighted and it.part == TOURNAMENT_NAME), None)
    return _tournament_row_of(name) if name else None


def clear_tournament_ticks(items: list[TextItem]) -> None:
    """A tournament's row is no checklist, whatever the tick rule found beside its labels."""
    for it in items:
        if it.part in TOURNAMENT_ROW_PARTS:
            it.ticked = None


def _tournament_parts(items: list[TextItem]) -> dict[str, str]:
    row = tournament_row(items)
    if row is None:
        return {}
    parts: dict[str, str] = {}
    for it in items:
        if it.shown and it.part and _tournament_row_of(it) == row and it.text.strip():
            parts.setdefault(it.part, " ".join(it.text.split()))
    return parts


def tournament_texts(items: list[TextItem]) -> set[str]:
    """Every text in the cursor's tournament row, to leave out of what a move says."""
    row = tournament_row(items)
    if row is None:
        return set()
    return {" ".join(it.text.split()) for it in items if it.shown and _tournament_row_of(it) == row}


def tournament_entry(items: list[TextItem], brief: bool = True) -> list[str]:
    """The tournament the cursor is on: name, status and entries; in full, its dates, conditions and rules."""
    parts = _tournament_parts(items)
    if TOURNAMENT_NAME not in parts:
        return []
    out = [parts[TOURNAMENT_NAME]]
    if parts.get(TOURNAMENT_STATUS):
        out.append(parts[TOURNAMENT_STATUS])
    entered, most = parts.get(TOURNAMENT_ENTERED[1]), parts.get(TOURNAMENT_MAX[1])
    full = parts.get(TOURNAMENT_FULL, "").strip("()")
    if entered and most:
        out.append(f"{parts.get(TOURNAMENT_ENTERED[0], 'Entered')} {entered} of {most}")
    elif most:
        out.append(f"{parts.get(TOURNAMENT_MAX[0], 'Max No. of Players')} {most}")
    if full:
        out.append(full)
    if brief:
        return out
    for label, value in TOURNAMENT_PERIODS:
        if parts.get(value):
            out.append(f"{parts.get(label, '')}: {_spoken_date(parts[value])}".lstrip(": "))
    conditions = [f"{parts[label]} {parts[value]}" for label, value in TOURNAMENT_CONDITIONS
                  if parts.get(label) and parts.get(value)]
    if conditions:
        out.append(f"{parts.get(TOURNAMENT_PRECONDITION, 'Precondition').strip('[]')}: {', '.join(conditions)}")
    rules = [parts[rule] for rule in TOURNAMENT_RULES if parts.get(rule)]
    if rules:
        out.append(f"{parts.get(TOURNAMENT_RULE_HEADING, 'Rule Settings').strip('[]')}: {', '.join(rules)}")
    return out


def tournament_details(items: list[TextItem]) -> str | None:
    """The panel triangle opens over the list, as one passage, or None while it is not open.

    "garnetmiki CUP Details. Host: garnetmiki. Registration Period: ...
    Precondition. Hardware: No Preference. ..." Each row a label and its
    value; a heading in brackets said without them.
    """
    shown = [it for it in items if it.shown]
    host = next((it for it in shown if it.part == TOURNAMENT_HOST and len(it.chain) > TOURNAMENT_PANEL_DEPTH), None)
    if host is None:
        return None
    panel = host.chain[TOURNAMENT_PANEL_DEPTH]
    inside = sorted((it for it in shown if panel in it.chain and it.text.strip()), key=lambda it: (it.y, it.x))
    rows: list[list[TextItem]] = []
    for it in inside:
        if rows and abs(rows[-1][0].y - it.y) <= TOURNAMENT_DETAILS_ROW:
            rows[-1].append(it)
        else:
            rows.append([it])
    out: list[str] = []
    headings: set[int] = set()
    for row in rows:
        row.sort(key=lambda it: it.x)
        if row[0].part == TOURNAMENT_NAME_LABEL:
            continue          # the heading names it already
        texts = [" ".join(it.text.split()) for it in row]
        if len(texts) == 1:
            out.append(texts[0].strip("[]"))
            headings.add(len(out) - 1)
        else:
            out.append(f"{texts[0]}: {_spoken_date(' '.join(texts[1:]))}")
    # "[Available Stages]" heads pictures alone: a heading with nothing after it says nothing.
    while out and len(out) - 1 in headings and len(out) > 1:
        out.pop()
    return phrase(out) if out else None


# ------------------------------------------------------------ fighting chance
#
# The shop's Fighting Chance sells readings, a draw of one prize or ten. On
# 2026-10-04 the user drew twice with a recorder running, and heard only the
# button of the purchase prompt and then nothing of the prize.
#
# The prompt asks "Do you want to purchase this content?" over a Price, a
# Balance and a Balance after purchase, each a label and a number in named
# elements ("valueNameElement" and "valueMoneyNameElement", "have...",
# "balance..."), the price beside the Fight Money picture, then its buttons:
# "Purchase with Fight Money" and "Buy with Fortune Tickets" (greyed with no
# tickets), or "Free Reading" alone for a first reading. The buttons are gold,
# so nothing read the rest as a prompt's message; `purchase_details` gives it
# for the narrator to say before the button, as it does for notices.
#
# A cutscene follows, the prize as a picture in a bubble, its only text the
# button hint in the corner ("Skip Cutscene", then "Next Screen"), a field the
# interface names "mText"; `cutscene_hint` says it with its button.
#
# Then "Items Obtained": the prize's name and description, a row naming each
# prize (one for a single reading; a ten reading is unseen), and the Luck
# Gauge, "0%" and "+0%" ("currentPoint", "addPoint"), which leftover Good Luck
# Charms fill toward a Fortune Ticket, so the description line says. It stood
# for fourteen seconds unsaid while the list behind it said its new price.
PURCHASE_QUESTION_MARK = "?"
PURCHASE_ROWS = (("valueNameElement", "valueMoneyNameElement"),
                 ("haveNameElement", "haveMoneyNameElement"),
                 ("balanceNameElement", "balanceMoneyNameElement"))
PURCHASE_AMOUNTS = frozenset(amount for _label, amount in PURCHASE_ROWS)
PURCHASE_PRICE = "Price"
FORTUNE_RESULT_HEADING = "Items Obtained"
FORTUNE_WINDOW_DEPTH = 4          # the heading's element, two holders, then the window
FORTUNE_NAME = "goodsNameElement"
FORTUNE_INFO = "goodsInfoElement"
FORTUNE_GAUGE = ("currentPoint", "addPoint")
CUTSCENE_HINT = "mText"
CUTSCENE_HINT_TOP = 900


def purchase_details(items: list[TextItem]) -> tuple[list[str], str] | None:
    """The purchase prompt's question and figures, and the button the cursor is on, or None."""
    shown = [it for it in items if it.shown]
    parts = {it.part: it for it in shown if it.part}
    if PURCHASE_ROWS[-1][0] not in parts:
        return None
    price = parts.get(PURCHASE_ROWS[0][0]) or parts[PURCHASE_ROWS[-1][0]]
    question = next((it for it in sorted(shown, key=lambda it: it.y)
                     if it.y < price.y and it.text.strip().endswith(PURCHASE_QUESTION_MARK)), None)
    out = [question.text.strip()] if question else []
    for label, amount in PURCHASE_ROWS:
        if label in parts and amount in parts:
            out.append(f"{parts[label].text.strip()} {parts[amount].text.strip()}")
    lowest = max(parts[label].y for label, _amount in PURCHASE_ROWS if label in parts)
    button = next((it for it in shown if it.highlighted and it.y > lowest), None)
    if button is None:
        return None
    return out, button.text.strip()


def fortune_result(items: list[TextItem]) -> str | None:
    """"Items Obtained: Ceremonial Salt. ... Luck Gauge 0%, +0%" while a reading's prizes show."""
    shown = [it for it in items if it.shown]
    heading = next((it for it in shown if it.text.strip() == FORTUNE_RESULT_HEADING
                    and len(it.chain) > FORTUNE_WINDOW_DEPTH), None)
    if heading is None:
        return None
    window = heading.chain[FORTUNE_WINDOW_DEPTH]
    inside = [it for it in shown if it is not heading and window in it.chain and it.text.strip()]
    names = [it for it in inside if it.part == FORTUNE_NAME]
    if not names:
        return None
    detail = min(names, key=lambda it: it.y)
    rows = sorted((it for it in names if it is not detail), key=lambda it: (round(it.y), it.x)) or [detail]
    prizes = _unique([" ".join(it.text.split()) for it in rows])
    out = [f"{FORTUNE_RESULT_HEADING}: {', '.join(prizes)}"]
    info = next((it for it in inside if it.part == FORTUNE_INFO), None)
    if info is not None and len(prizes) == 1:
        # "[Slots Used: 1 Max Owned: 5]" heads some descriptions.
        out.append(re.sub(r"^\[([^\]]*)\]\s*", r"\1. ", " ".join(info.text.split())))
    gauge = [next((it.text.strip() for it in inside if it.part == part), "") for part in FORTUNE_GAUGE]
    if gauge[0]:
        out.append(f"Luck Gauge {', '.join(filter(None, gauge))}")
    return phrase(out)


def _fortune_window(shown: list[TextItem]) -> int | None:
    heading = next((it for it in shown if it.text.strip() == FORTUNE_RESULT_HEADING
                    and len(it.chain) > FORTUNE_WINDOW_DEPTH), None)
    return heading.chain[FORTUNE_WINDOW_DEPTH] if heading else None


def fortune_texts(items: list[TextItem]) -> set[str]:
    """Every text on a reading's prize screen, to tell its moves from the list's behind it."""
    shown = [it for it in items if it.shown]
    window = _fortune_window(shown)
    if window is None:
        return set()
    return {" ".join(it.text.split()) for it in shown if window in it.chain}


def fortune_detail(items: list[TextItem]) -> str | None:
    """The prize the cursor is on, its description and the Luck Gauge, for the read key."""
    shown = [it for it in items if it.shown]
    window = _fortune_window(shown)
    if window is None:
        return None
    inside = [it for it in shown if window in it.chain and it.text.strip()]
    names = [it for it in inside if it.part == FORTUNE_NAME]
    if not names:
        return None
    out = [" ".join(min(names, key=lambda it: it.y).text.split())]
    info = next((it for it in inside if it.part == FORTUNE_INFO), None)
    if info is not None:
        out.append(re.sub(r"^\[([^\]]*)\]\s*", r"\1. ", " ".join(info.text.split())))
    gauge = [next((it.text.strip() for it in inside if it.part == part), "") for part in FORTUNE_GAUGE]
    if gauge[0]:
        out.append(f"Luck Gauge {', '.join(filter(None, gauge))}")
    return phrase(out)


# The Gallery's Good Luck Charms: inside a category, a list of what was won
# ("Mini Psycho Drive", "Knife") at x 491 and above it a panel with the item
# the cursor is on and what it does ("Gradually fills the V-Gauge during
# battle. ..."), parts named as the shop's ("goodsNameElement",
# "goodsInfoElement"). The user asked on 2026-10-05 to hear what an item does
# once the cursor has stayed on it a second.
GOOD_LUCK_CHARMS = "Good Luck Charms"
PANEL_COLUMN = 20


def charm_description(items: list[TextItem]) -> tuple[bool, str | None]:
    """In Good Luck Charms, the description of the item the cursor is on.

    (False, None) elsewhere; (True, None) while there is no item lit or the
    panel still shows another one.
    """
    shown = [it for it in items if it.shown]
    if not any(it.highlighted and it.text.strip() == GOOD_LUCK_CHARMS for it in shown):
        return False, None
    row = next((it for it in shown if it.selected and it.part == FORTUNE_NAME), None)
    info = next((it for it in shown if it.part == FORTUNE_INFO and it.text.strip()), None)
    if row is None or info is None:
        return True, None
    panel = next((it for it in shown if it.part == FORTUNE_NAME and not it.selected
                  and abs(it.x - info.x) <= PANEL_COLUMN and it.y < info.y), None)
    if panel is None or panel.text.strip() != row.text.strip():
        return True, None
    return True, re.sub(r"^\[([^\]]*)\]\s*", r"\1. ", " ".join(info.text.split()))


def cutscene_hint(items: list[TextItem]) -> str | None:
    """A cutscene's button hint with its button, "A, Next Screen", while one shows."""
    hint = next((it for it in items if it.shown and it.part == CUTSCENE_HINT and it.y >= CUTSCENE_HINT_TOP
                 and it.text.strip()), None)
    if hint is None:
        return None
    return button_hint_words(hint) if hint.buttons else " ".join(hint.text.split())


# --------------------------------------------------------------- character story
#
# Story, Character Story, then a fighter: their chapters down the middle, each
# a number at x 517 with what is under it, and their profile on the right. A
# chapter holds its title and, for a fight, "VS" and the opponent's name, the
# name drawn a few pixels above "VS" ("Apprentice Alley" at (580, 490),
# "DHALSIM" (633, 538), "VS" (581, 542)); an epilogue holds its title alone,
# a locked chapter "???", and one chapter of Oro's held nothing but its number.
# Read in screen order they came out as "3. Apprentice Alley. DHALSIM. VS",
# "1. ???" and "2" (2026-09-17).

STORY_CHAPTER_X = 517
STORY_CHAPTER_TOLERANCE = 12
STORY_CHAPTER_HEIGHT = 110     # how far under its number a chapter's texts reach
STORY_LOCKED = "???"
STORY_VERSUS = "VS"
# The profile beside the chapters: the fighter's name and lines under it.
STORY_PROFILE_X = 1197
STORY_PROFILE_LABELS = ("Height", "Weight", "Job / Affiliation", "Likes")


def _story_chapter_parts(items: list[TextItem]) -> tuple[TextItem, list[TextItem]] | None:
    lit = [it for it in items if it.shown and it.selected]
    number = next((it for it in lit if it.text.strip().isdigit()
                   and abs(it.x - STORY_CHAPTER_X) <= STORY_CHAPTER_TOLERANCE), None)
    if number is None:
        return None
    under = [it for it in lit if it is not number and it.x > number.x
             and 0 <= it.y - number.y <= STORY_CHAPTER_HEIGHT]
    return number, under


# General Story's lists of chapters and of a chapter's scenes are built as
# Character Story's chapters are, a number at x 507 and a name beside it
# ("cutNumber", "cutName"), with the side panel naming the place, "Act 1
# Chapter 1 Scene 2" (a string of the game's, Stor_Gene_0085). A scene with no
# fight has no name, so it was said as "Chapter 2" alone (2026-10-04). Each
# row carries ribbons, "clearIconEasy" and "clearIconEx", shown once cleared
# on the Difficulty Setting's NORMAL and EXTRA, and a "lockIcon"; the number
# gets them as its note (`ScaleformText._note_story_clears`).
GENERAL_STORY = "General Story"
STORY_NUMBER = "cutNumber"
STORY_SCENE_PLACE = re.compile(r"^Act \d+ Chapter \d+ Scene \d+$")
STORY_CLEAR_PARTS = {"clearIconEasy": "Normal", "clearIconEx": "Extra"}
STORY_LOCK_PART = "lockIcon"
STORY_ROW_DEPTH = 2


def in_general_story(items: list[TextItem]) -> bool:
    return any(it.shown and it.highlighted and it.text.strip() == GENERAL_STORY for it in items)


def story_clear_words(shown_parts: set[str]) -> str:
    """"Cleared on Normal and Extra", "Not cleared" or "Locked", from the ribbons a row shows."""
    if STORY_LOCK_PART in shown_parts:
        return "Locked"
    cleared = [level for part, level in STORY_CLEAR_PARTS.items() if part in shown_parts]
    return f"Cleared on {' and '.join(cleared)}" if cleared else "Not cleared"


def story_chapter(items: list[TextItem], with_note: bool = False) -> str | None:
    """"Chapter 3, Apprentice Alley, versus DHALSIM" for the chapter selected, or None.

    In General Story's list of a chapter's scenes, "Scene 2" where the side
    panel says it is one. `with_note` adds its ribbons, "Cleared on Normal",
    which a move says after it anyway.
    """
    found = _story_chapter_parts(items)
    if found is None:
        return None
    number, under = found
    texts = [" ".join(it.text.split()) for it in sorted(under, key=lambda it: (it.y, it.x))]
    scenes = any(it.shown and it.part == STORY_NUMBER and STORY_SCENE_PLACE.match(it.text.strip()) for it in items)
    words = [f"{'Scene' if scenes else 'Chapter'} {number.text.strip()}"]
    if STORY_LOCKED in texts:
        return ", ".join(words + ["locked"])
    names = fighter_names()
    opponent = next((t for t in texts if t in names), None)
    words += [t for t in texts if t not in names and t != STORY_VERSUS]
    if opponent:
        words.append(f"versus {opponent}")
    said = ", ".join(words)
    return phrase([said, number.note]) if with_note and number.note else said


def story_chapter_texts(items: list[TextItem]) -> set[str]:
    """What the selected chapter is made of, so a move naming it can be replaced."""
    found = _story_chapter_parts(items)
    if found is None:
        return set()
    number, under = found
    return {number.text.strip()} | {" ".join(it.text.split()) for it in under}


def story_profile(items: list[TextItem]) -> list[str]:
    """The fighter's profile beside their chapters, for the read key."""
    if _story_chapter_parts(items) is None:
        return []
    column = sorted((it for it in items if it.shown and abs(it.x - STORY_PROFILE_X) <= STORY_CHAPTER_TOLERANCE),
                    key=lambda it: it.y)
    return [" ".join(it.text.replace(" : ", ": ").split()) for it in column if it.text.strip()]


# ------------------------------------------------------------- fighter profile
#
# A player's Fighter Profile (CFN, then View Fighter Profile) lists its pages
# down the left. On the KO Ratio and KO'd Ratio pages, choosing one moves the
# cursor to a match-up picked on two rows, the fighter at (855, 359) and the
# opponent at (855, 408), "All Characters" until one is picked, each changed
# with left and right. The row the cursor is on is drawn in black
# (`_mark_dark_label`). Beside them in the same panel a column of labels, each
# with its figure under it ("Normal Attack" "0" ... "Other" "0"), "---" while
# it loads or where there is none, and "ROUND K.O." beside the column, the
# chart's title. Moving says the name; Alt R gives the match-up and figures.
# Read live on 2026-09-22.

MATCHUP_ANY = "All Characters"
MATCHUP_NO_DATA = "---"
MATCHUP_REACH = 4        # how far up the two rows' texts meet
PROFILE_COLUMN = 20      # texts this close along x share a column
PROFILE_VALUE_BELOW = 40  # and a figure sits this close under its label


def _matchup_rows(items: list[TextItem]) -> tuple[TextItem, TextItem, int] | None:
    """The fighter's and opponent's rows, top first, and the panel holding them."""
    names = fighter_names() | {MATCHUP_ANY}
    rows = [it for it in items if it.shown and it.text.strip() in names and it.chain]
    picked = next((it for it in rows if it.chosen and max(it.tint[:3]) <= DARK_LABEL), None)
    if picked is None:
        return None
    for level in range(1, min(MATCHUP_REACH, len(picked.chain) - 1) + 1):
        others = [it for it in rows if it is not picked and picked.chain[level] in it.chain]
        if len(others) == 1:
            top, bottom = sorted((picked, others[0]), key=lambda it: it.y)
            return top, bottom, picked.chain[level + 1]
        if others:
            return None
    return None


def _is_figure(text: str) -> bool:
    return text == MATCHUP_NO_DATA or any(c.isdigit() for c in text)


def _label_or_figure(text: str) -> bool:
    """A label naming a figure ("WINS: "), a figure ("42.86%", "378", "---") or one with its
    label ("Lv. 20", "EXP ---/---"), never a prompt's answer. Character Level lists each
    fighter beside the last two, and every name was read as a prompt's answer (2026-09-23)."""
    text = text.strip()
    return (text.endswith(":") or MATCHUP_NO_DATA in text or any(c.isdigit() for c in text)
            or (text != "" and not any(c.isalpha() for c in text)))


def matchup_details(items: list[TextItem]) -> list[str]:
    """"ZEKU versus All Characters", then each figure on the page, for the read key."""
    found = _matchup_rows(items)
    if found is None:
        return []
    top, bottom, panel = found
    texts = [it for it in items if it.shown and panel in it.chain and it is not top
             and it is not bottom and it.text.strip()]
    columns: list[list[TextItem]] = []
    for it in sorted(texts, key=lambda it: it.x):
        if columns and it.x - columns[-1][0].x <= PROFILE_COLUMN:
            columns[-1].append(it)
        else:
            columns.append([it])
    said = [f"{top.text.strip()} versus {bottom.text.strip()}"]
    for column in columns:
        column.sort(key=lambda it: it.y)
        at = 0
        while at < len(column):
            label = " ".join(column[at].text.split())
            below = column[at + 1] if at + 1 < len(column) else None
            if (below is not None and not _is_figure(label) and _is_figure(below.text.strip())
                    and below.y - column[at].y <= PROFILE_VALUE_BELOW):
                figure = below.text.strip()
                said.append(f"{label} {'no data' if figure == MATCHUP_NO_DATA else figure}")
                at += 2
            else:
                said.append(label)
                at += 1
    return said


# The profile's other pages (Win Ratio, Battle Count, Character Level, Fight
# Money Earned and the rest) show their figures right of the list of pages,
# in one panel with the player's (Steam ID, Player Level, League Points), the
# player's in a panel of its own inside it: whatever else is in the right-hand
# panel is the page. Alt R reads it: each label with the figure under it
# ("TOTAL MATCHES: 12426"), rows of a table left to right ("RYU. WINS: 42.86%.
# MATCH: 378"). Read live on 2026-09-23, where moving to a page said its name
# and nothing gave its figures.

PROFILE_MARK = "Steam ID:"
PROFILE_PANEL_MARK = "Player Level"
PROFILE_ROW_GAP = 30     # texts in one row of a table sit this close in y


def profile_page_details(items: list[TextItem]) -> list[str]:
    """The profile page chosen in the list, then its figures, for the read key."""
    shown = [it for it in items if it.shown and it.chain]
    steam = next((it for it in shown if it.text.strip().startswith(PROFILE_MARK)), None)
    if steam is None:
        return []
    movie = steam.chain[-1]
    chosen = [it for it in shown if it.chosen and not it.highlighted and it.chain[-1] == movie]
    if not chosen:
        return []
    entry = min(chosen, key=lambda it: it.x)   # the list of pages is the leftmost column
    common = next((c for c in entry.chain if c in steam.chain), None)
    if common is None or common not in steam.chain[1:]:
        return []
    # The right-hand panel: the branch of the list's and the player's common
    # ancestor that holds the player's panel. The player's panel: what holds
    # both the Steam ID and the Player Level.
    right = steam.chain[steam.chain.index(common) - 1]
    level = next((it for it in shown if it.text.strip() == PROFILE_PANEL_MARK and right in it.chain), None)
    player = next((c for c in steam.chain[1:] if level is not None and c in level.chain), steam.chain[1])
    page = [it for it in shown if right in it.chain and player not in it.chain and it.text.strip()]
    if not page:
        return [" ".join(entry.text.split())]
    # A label with its figure under it in one column, as `matchup_details`.
    used, pieces = set(), []
    for it in sorted(page, key=lambda it: (it.y, it.x)):
        if id(it) in used:
            continue
        label = " ".join(it.text.split())
        below = next((o for o in sorted(page, key=lambda o: o.y) if id(o) not in used and o is not it
                      and abs(o.x - it.x) <= PROFILE_COLUMN and 0 < o.y - it.y <= PROFILE_VALUE_BELOW), None)
        used.add(id(it))
        if below is not None and not _is_figure(label) and _is_figure(below.text.strip()):
            used.add(id(below))
            figure = " ".join(below.text.split())
            label = f"{label} {'no data' if figure == MATCHUP_NO_DATA else figure}"
        pieces.append((it.y, it.x, label))
    # Rows of a table, top to bottom, each left to right.
    rows: list[list[tuple[float, float, str]]] = []
    for piece in sorted(pieces):
        if rows and piece[0] - rows[-1][0][0] <= PROFILE_ROW_GAP:
            rows[-1].append(piece)
        else:
            rows.append([piece])
    said = [" ".join(entry.text.split())]
    for row in rows:
        said += [text for _y, _x, text in sorted(row, key=lambda p: p[1])]
    return said


# -------------------------------------------------------------- arcade results
#
# Arcade's result screen scores the fight down its left side, each label with
# its points a row lower and further right, the rows slanting: "REWARD"
# "22140", "TIME" "1000", "VITALITY" "440", "STRAIGHT VICTORY" "6000", then
# "SCORE" with what the fight added ("+29980") and the run's total ("158650").
# After a bonus stage the first row is the barrels broken, "x12", with their
# points. Only the next opponent's cards were ever said; the user heard the
# score by pressing Alt A on 2026-09-16. Read live from both screens.

ARCADE_SCORE = "SCORE"
ARCADE_RESULT_LEFT = 900
ARCADE_VALUE_BELOW = (15, 85)    # how far under its label a value sits
ARCADE_VALUE_RIGHT = 150         # and at least how far to its right
_ARCADE_NUMBER = re.compile(r"^[+-]?[\d,]+$")
_ARCADE_COUNT = re.compile(r"^x(\d+)$")
_ARCADE_NOT_LABELS = {RESULT_HEADING, *RESULT_OUTCOMES, "PLAYER 1", "PLAYER 2",
                      ARCADE_NEXT_STAGE, ARCADE_FINAL_STAGE}
# Rows left out of the sentence at the user's request: vitality comes back in
# full for the next fight, so its row was not worth hearing.
ARCADE_UNSAID = ("VITALITY",)


def arcade_result_summary(items: list[TextItem]) -> str | None:
    """"REWARD 22140. TIME 1000. VITALITY 440. Score plus 29980, total 158650."

    None away from the screen, and until the score and total are there, which
    arrive last, so the sentence is said once and whole.
    """
    if not any(it.shown and it.text.strip() == RESULT_HEADING for it in items):
        return None
    left = [it for it in items if it.shown and it.x < ARCADE_RESULT_LEFT and it.text.strip()]
    labels = sorted((it for it in left if not _ARCADE_NUMBER.fullmatch(it.text.strip())
                     and it.text.strip() not in _ARCADE_NOT_LABELS and "\n" not in it.text.strip()),
                    key=lambda it: it.y)
    parts, score = [], None
    for label in labels:
        values = sorted((v for v in left if _ARCADE_NUMBER.fullmatch(v.text.strip())
                         and ARCADE_VALUE_BELOW[0] <= v.y - label.y <= ARCADE_VALUE_BELOW[1]
                         and v.x - label.x >= ARCADE_VALUE_RIGHT), key=lambda v: v.y)
        if not values:
            continue
        name = " ".join(label.text.split())
        numbers = [v.text.strip() for v in values]
        if name in ARCADE_UNSAID:
            continue
        if name == ARCADE_SCORE:
            if len(numbers) >= 2:
                score = f"Score {numbers[0].replace('+', 'plus ')}, total {numbers[1]}"
            continue
        count = _ARCADE_COUNT.fullmatch(name)
        # The bonus stage counts barrels, as its tips say, drawn beside a picture.
        parts.append(f"{count.group(1)} barrels, {numbers[0]}" if count else f"{name} {numbers[0]}")
    if score is None:
        return None
    return phrase(parts + [score])


# --------------------------------------------------------------- online results
#
# A match ends with a banner across the middle of the stage, "YOU WIN" at
# (960, 540) or "YOU LOSE" at (960, 520), which nothing selected and nothing
# said: online with a friend on 2026-09-15 the user heard neither, and then
# only "Play Again" once the result screen's button arrived.
#
# That result screen is laid out nothing like the offline one, so
# `result_summary` gives up on it. It shows the player's own side alone:
# "PLAYER 2" over their name and title with "WIN" or "LOSE" above, and on the
# right a TOTAL panel with the running score of the room ("1 WIN",
# "0 LOSSES") and the rule being played ("First To 10"). The opponent is not
# named anywhere on it.

MATCH_BANNERS = ("YOU WIN", "YOU LOSE", "DRAW", "TIME UP")
MATCH_BANNER_MIDDLE = 300      # how far from the middle of the stage it may sit
_ONLINE_TALLY = re.compile(r"^(\d+)\s+(WIN|WINS|LOSS|LOSSES)$", re.I)
_ONLINE_RULE = re.compile(r"^(?:First To|Best Of)\s+\d+$", re.I)


def match_banner(items: list[TextItem]) -> str | None:
    """"YOU WIN" or "YOU LOSE" as a match ends, or None."""
    for it in items:
        text = " ".join(it.text.split())
        if (it.shown and text.upper() in MATCH_BANNERS
                and abs(it.x - STAGE_WIDTH / 2) <= MATCH_BANNER_MIDDLE):
            return text.upper()
    return None


def online_result_summary(items: list[TextItem]) -> str | None:
    """"You lose. Total 1 win, 3 losses. First to 10.", or None off that screen.

    Waits for the totals, which arrive after the rest, so it is said once and
    whole rather than growing as the screen fills in.
    """
    shown = [it for it in items if it.shown]
    if not any(it.text.strip() == RESULT_HEADING for it in shown):
        return None
    outcome = next((it.text.strip() for it in shown if it.text.strip() in RESULT_OUTCOMES), None)
    tallies = [_ONLINE_TALLY.fullmatch(" ".join(it.text.split()))
               for it in sorted(shown, key=lambda it: it.y)]
    tallies = [m for m in tallies if m]
    if outcome is None or not tallies:
        return None
    parts = [f"You {RESULT_VERBS[outcome].rstrip('s')}"]
    parts.append("Total " + ", ".join(f"{m.group(1)} {m.group(2).lower()}" for m in tallies))
    rule = next((" ".join(it.text.split()) for it in shown
                 if _ONLINE_RULE.fullmatch(" ".join(it.text.split()))), None)
    if rule:
        parts.append(rule)
    return phrase(parts)


# ------------------------------------------------------------------ lounge chat
#
# A Battle Lounge keeps its whole chat log in one text field at the top right,
# newest entry first: "[11:45 PM] jamestoh" with the message indented on the
# next line, or a line of its own for what the room does ("[11:34 PM]
# jamestoh has entered the room."). Nothing selects it, so none of it was ever
# said and the user heard nothing while their friend typed. New entries are
# said as they arrive, oldest of them first; the log that is already there on
# arriving is history, not news (see `Narrator.step`).

LOUNGE_CHAT_LEFT = 1000
LOUNGE_CHAT_TOP = 200
_CHAT_ENTRY = re.compile(r"^\[\s*\d{1,2}:\d{2}(?::\d{2})?\s*(?:[AP]M)?\s*\]\s*(.*)$", re.I)


def lounge_chat(items: list[TextItem]) -> list[str]:
    """The lounge's chat as sentences, newest first, or nothing off that screen."""
    field = next((it for it in items
                  if it.shown and it.x >= LOUNGE_CHAT_LEFT and it.y <= LOUNGE_CHAT_TOP
                  and _CHAT_ENTRY.match(it.text.strip().splitlines()[0] if it.text.strip() else "")), None)
    if field is None:
        return []
    lines = [line for line in field.text.splitlines() if line.strip()]
    out, n = [], 0
    while n < len(lines):
        entry = _CHAT_ENTRY.match(lines[n].strip())
        if entry is None:
            n += 1
            continue
        who = entry.group(1).strip()
        message = ""
        if n + 1 < len(lines) and _CHAT_ENTRY.match(lines[n + 1].strip()) is None:
            message = " ".join(lines[n + 1].split())
            n += 1
        out.append(f"{who} says, {message}" if message else who)
        n += 1
    return out


# ---------------------------------------------------------------- notice lists
#
# After logging in, the main menu opens under notices, one after another, each
# a panel holding a title, one scrolling text and one Close button. The text is
# entries separated by blank lines, each a name, perhaps a detail line, and a
# DEADLINE line:
#
#   Current Missions: "Perform a cross-up 10 time(s)!", then "DEADLINE:Sep 15,
#   2026, 9:00:00 PM (Days left: 1) Reward: 50", a Fight Money picture before
#   the amount.
#
#   Currently Available Extra Battle (not completed): "[Quick & Immovable] Get
#   the Crossover Costume! [2]", "Costume: RASHID : Airman", "DEADLINE:Sep 14,
#   2026, 9:00:00 PM ( 4:50 remaining)", "Reward: "Forest" Gem, 100 EXP", a
#   picture before each reward and the costume. The time left is hours and
#   minutes as the notice was built: 4:50 before 9 PM, at 4:10 PM.
#
# Close is plain white, not built as a prompt's chosen button, so no rule
# marked it, and the main menu's cursor starts on the advert banner behind,
# which is marked: the first notice said only "UPGRADE KIT AVAILABLE NOW". The
# title field sits at zero alpha while plainly drawn; see `_show_notice_title`.

NOTICE_BUTTON = "Close"
NOTICE_DEADLINE = re.compile(
    r"^DEADLINE:\s*(?P<deadline>.*?)\s*(?:\((?P<left>[^)]*)\))?\s*(?:Reward:\s*(?P<reward>.*?))?\s*$")
NOTICE_REWARD = re.compile(r"^Reward:\s*(?P<reward>.*?)\s*$")
NOTICE_COSTUME = re.compile(r"^Costume:\s*(?P<who>[^:]+?)\s*:\s*(?P<what>.+?)\s*$")
# Arriving says less than the read key does, and says so, at the user's request.
NOTICE_MORE = "Press Alt R for more information."
NOTICE_TITLE_MAX = 80
# How far above a notice's text and its Close button their shared panel may be.
NOTICE_PANEL_LEVELS = 4
MONTH_WORDS = {"Jan": "January", "Feb": "February", "Mar": "March", "Apr": "April", "Jun": "June",
               "Jul": "July", "Aug": "August", "Sep": "September", "Oct": "October", "Nov": "November",
               "Dec": "December"}


def notice_entries(text: str) -> list[tuple[str, list[str], str, str, str]]:
    """Each entry in a notice's list: its name, other lines, deadline, time left and reward."""
    out = []
    for block in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        deadline = next((m for m in map(NOTICE_DEADLINE.match, lines[1:]) if m), None)
        if deadline is None:
            continue
        reward = deadline["reward"] or next((m["reward"] for m in map(NOTICE_REWARD.match, lines[1:]) if m), "")
        extras = [line for line in lines[1:] if not NOTICE_DEADLINE.match(line) and not NOTICE_REWARD.match(line)]
        out.append((lines[0], extras, deadline["deadline"], (deadline["left"] or "").strip(), reward))
    return out


def _counted(text: str) -> str:
    """"10 time(s)" as "10 times" and "1 match(es)" as "1 match", by the first number."""
    number = re.search(r"\d+", text)
    one = number is not None and int(number.group()) == 1
    return re.sub(r"(\w)\((e?s)\)", lambda m: m.group(1) + ("" if one else m.group(2)), text)


def _spoken_date(text: str) -> str:
    """"Sep 15, 2026, 9:00:00 PM" as "September 15, 2026, 9:00 PM"."""
    text = re.sub(r"\b(\d{1,2}:\d\d):\d\d\b", r"\1", text)
    return re.sub(r"\b(" + "|".join(MONTH_WORDS) + r")\b", lambda m: MONTH_WORDS[m.group()], text)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _time_left(left: str) -> str:
    """"Days left: 1" as "1 day left", "4:50 remaining" as "4 hours 50 minutes remaining"."""
    days = re.fullmatch(r"Days left:\s*(\d+)", left)
    if days:
        return f"{_plural(int(days.group(1)), 'day')} left"
    clock = re.fullmatch(r"(\d+):(\d\d) remaining", left)
    if clock:
        hours, minutes = int(clock.group(1)), int(clock.group(2))
        parts = [_plural(hours, "hour")] if hours else []
        if minutes or not hours:
            parts.append(_plural(minutes, "minute"))
        return " ".join(parts) + " remaining"
    return left


def _notice_list(shown: list[TextItem]) -> tuple[TextItem, TextItem] | None:
    """A notice's list text and its Close button, while such a notice shows."""
    for text in shown:
        if not text.chain or "DEADLINE:" not in text.text or not notice_entries(text.text):
            continue
        for button in shown:
            if button.text.strip() != NOTICE_BUTTON or not button.chain:
                continue
            panel = next((obj for obj in text.chain[1:NOTICE_PANEL_LEVELS + 1] if obj in button.chain), None)
            if panel is not None and button.chain.index(panel) <= NOTICE_PANEL_LEVELS:
                return text, button
    return None


def mark_notice(shown: list[TextItem]) -> None:
    """Close is a notice's selection, and nothing behind the notice is.

    Gold behind it stays gold, as behind any prompt; only marks made by the
    rules without gold, such as the banner's, are cleared outside the
    notice's movie.
    """
    found = _notice_list(shown)
    if found is None:
        return
    text, button = found
    for it in shown:
        if it.chosen and it.chain and it.chain[-1] != text.chain[-1]:
            it.chosen = False
    button.chosen = True


def _and_list(names: list[str]) -> str:
    """"RASHID, BALROG and SAGAT"."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def notice_details(items: list[TextItem], brief: bool = False) -> list[str]:
    """A notice's title and list as sentences; `brief` for arriving.

    In full an entry says its name and any detail line, the time left and
    deadline, and the reward: "Perform a cross-up 10 times! 1 day left,
    deadline September 15, 2026, 9:00 PM. Reward 50 Fight Money."

    Brief says each name once, with whose costumes it offers, then that Alt R
    says more, as the user asked: four entries of "[Quick & Immovable] Get
    the Crossover Costume! [2]" differing only in their costume line become
    that name and "For RASHID, BALROG, SAGAT and MENAT".
    """
    shown = [it for it in items if it.shown]
    found = _notice_list(shown)
    if found is None:
        return []
    text, button = found
    holder = text.chain[1] if len(text.chain) > 1 else None
    title = next((it.text.strip() for it in shown
                  if it is not text and it is not button and holder in it.chain
                  and 0 < len(it.text.strip()) <= NOTICE_TITLE_MAX and "\n" not in it.text.strip()), None)
    sentences = [title] if title else []
    entries = notice_entries(text.text)
    if brief:
        whose: dict[str, list[str]] = {}
        for name, extras, *_rest in entries:
            owners = whose.setdefault(name, [])
            for m in filter(None, map(NOTICE_COSTUME.match, extras)):
                if m["who"] not in owners:
                    owners.append(m["who"])
        for name, owners in whose.items():
            sentences.append(_counted(name))
            if owners:
                sentences.append(f"For {_and_list(owners)}")
        entries = []
        sentences.append(NOTICE_MORE)
    for name, extras, deadline, left, reward in entries:
        sentences.append(_counted(name))
        sentences += extras
        when = f"deadline {_spoken_date(deadline)}"
        sentences.append(f"{_time_left(left)}, {when}" if left else when)
        if reward:
            sentences.append(f"Reward {reward}")
    # A picture left as the game's space doubles the space beside it.
    return [" ".join(s.split()) for s in sentences]


# ---------------------------------------------------------------- status lines
#
# Starting the game shows one line at a time at the foot of the title screen,
# "Applying Title Update Ver.07.011...", "Connecting to server...", "Logging
# into the server...", with nothing else and nothing selected, so nothing was
# said. In every log so far only these were a screen's one text ending "...".

STATUS_MAX = 60


def status_line(items: list[TextItem]) -> str | None:
    """A screen's only text when it is a status line such as "Logging into the server..."."""
    shown = [it for it in items if it.shown and it.text.strip()]
    if len(shown) != 1 or shown[0].selected:
        return None
    text = shown[0].text.strip()
    return text if text.endswith("...") and len(text) <= STATUS_MAX else None


# -------------------------------------------------------------- demonstrations
#
# Challenges' Demonstrations explain the game in parts, each a page over the
# dimmed fight followed by a short replay. The first page is a title and its
# explanation ("Moving" at (960, 344), "By pressing the left or right
# directional buttons..." at (960, 480)); later ones a caption alone at (960,
# 257), with pictures of the inputs in it. Each page then waits for a button,
# showing "Start Demonstration" or "Proceed" at (960, 960) about a second after
# its text, in a holder beside the page's own under one object. Nothing is
# selected, so nothing was said, and on 2026-09-15 the user sat on the first
# page not knowing it waited.
#
# While one loads, a tips screen shows "DEMONSTRATION TIPS" at (135, 257), "TIP
# 2" and the tip, heading first and the rest a fifth of a second later, the tip
# and its label under the heading's parent. Only the heading was said, since
# nothing moved when the rest came. On a quick load it shows for a tenth of a
# second. Other modes' tips screens use the headings below.

DEMO_BUTTONS = ("Start Demonstration", "Proceed")
DEMO_BUTTON_Y = 960.0
TIPS_HEADINGS = ("DEMONSTRATION TIPS", "ARCADE MODE TIPS", "SURVIVAL MODE TIPS", "EXTRA BATTLE TIPS",
                 "TIPS FOR TRIALS", "TIP")
TIPS_LABEL = re.compile(r"TIPS? \d+")


def demonstration_page(items: list[TextItem]) -> str | None:
    """"Moving. By pressing the left or right directional buttons, ... Start Demonstration" once a page waits."""
    shown = [it for it in items if it.shown]
    button = next((it for it in shown if not it.selected and it.text.strip() in DEMO_BUTTONS
                   and abs(it.y - DEMO_BUTTON_Y) <= TOAST_TOLERANCE and len(it.chain) >= 3), None)
    if button is None:
        return None
    page = button.chain[-2]
    texts = sorted((it for it in shown if it is not button and not it.selected and it.y < button.y
                    and len(it.chain) >= 2 and it.chain[-2] == page and it.chain[-1] == button.chain[-1]),
                   key=lambda it: (it.y, it.x))
    if not texts:
        return None
    return phrase([" ".join(it.text.split()) for it in texts] + [button.text])


# Story's Tutorial is a fight against Ken with one instruction at a time where
# a demonstration's caption goes, (960, 257), and no button to wait on: "Try
# moving closer to Ken. \nPressing the right button or left button will move
# your character in that direction. ..." It waits for the player to do it.
# Its instructions are the game's `ID_SYS_Stor_Tuto_` strings, and the first
# line of each, the yellow heading, holds no pictures, so a shown text whose
# first line opens one of them is the instruction. Buttons are pictures of the
# default pad with the action after them in brackets, "{button_X} (Light
# {punch})"; the action is what the player knows, so it is said alone.

TUTORIAL_KEY = "_Stor_Tuto_"
_FONT_TAG = re.compile(r"\{font_[^}]*\}")
TUTORIAL_ACTION = re.compile(r"(?:\bthe\s+)?\(((?:Light|Medium|Hard)\s+(?:punch|kick))\)", re.IGNORECASE)
_tutorial_openings: frozenset[str] | None = None


def tutorial_openings() -> frozenset[str]:
    """The first line of each of the Tutorial's instructions, from the game's strings."""
    global _tutorial_openings
    if _tutorial_openings is None:
        try:
            table = json.loads(STRINGS_FILE.read_text(encoding="utf-8"))["strings"]
            _tutorial_openings = frozenset(
                _FONT_TAG.sub("", text).splitlines()[0].strip()
                for key, text in table.items() if TUTORIAL_KEY in key and text.strip())
        except (OSError, ValueError, KeyError, AttributeError, IndexError):
            _tutorial_openings = frozenset()
    return _tutorial_openings


def tutorial_instruction(items: list[TextItem]) -> str | None:
    """"Try moving closer to Ken. Pressing the right button or left button ..." while the Tutorial shows one."""
    openings = tutorial_openings()
    for it in items:
        lines = it.text.strip().splitlines()
        if it.shown and not it.selected and lines and lines[0].strip() in openings:
            said = " ".join(it.text.split())
            return TUTORIAL_ACTION.sub(lambda m: m.group(1).lower(), said)
    return None


# Story scenes, the Tutorial's opening among them, caption each line with the
# speaker at (160, 810) and the line at (960, 914), in one holder. The voices
# may be in English, so these are said only when the player turns subtitles on
# (Alt T); the rule for an Arcade ending's caption had been reading the longer
# lines by accident.

SUBTITLE_SPEAKER_AT = (160.0, 810.0)
SUBTITLE_LINE_AT = (960.0, 914.0)
# General Story's scenes caption a line with no speaker, a little lower. The
# same place holds a fighter's words before a fight in Arcade and Survival ("My
# iron body is invincible! So beware!") and Ken's during the Tutorial's fight:
# every text logged there is something a fighter says aloud (2026-09-22).
SUBTITLE_ALONE_AT = (960.0, 920.0)


def _at(it: TextItem, place: tuple[float, float]) -> bool:
    return abs(it.x - place[0]) <= TOAST_TOLERANCE and abs(it.y - place[1]) <= TOAST_TOLERANCE


def subtitle(items: list[TextItem]) -> tuple[str, str] | None:
    """The speaker and line of a story scene's subtitle, if one shows; the speaker is "" if none is named."""
    shown = [it for it in items if it.shown and it.chain]
    speaker = next((it for it in shown if _at(it, SUBTITLE_SPEAKER_AT)), None)
    if speaker is not None and len(speaker.chain) >= 2:
        line = next((it for it in shown if _at(it, SUBTITLE_LINE_AT) and speaker.chain[1] in it.chain), None)
        if line is not None:
            return speaker.text.strip(), " ".join(line.text.split())
    alone = next((it for it in shown if _at(it, SUBTITLE_ALONE_AT) and not it.selected and it.text.strip()), None)
    if alone is not None:
        return "", " ".join(alone.text.split())
    return None


def tips_screen(items: list[TextItem]) -> tuple[bool, str | None]:
    """Whether a mode's tips screen shows, and "DEMONSTRATION TIPS. With the ..." once its tip does."""
    shown = [it for it in items if it.shown]
    heading = next((it for it in shown if it.text.strip() in TIPS_HEADINGS and len(it.chain) >= 2), None)
    if heading is None:
        return False, None
    holder = heading.chain[1]
    tips = [it for it in shown if it is not heading and holder in it.chain
            and not TIPS_LABEL.fullmatch(it.text.strip()) and it.text.strip()]
    if not tips:
        return True, None
    tip = max(tips, key=lambda it: len(it.text))
    # The Tutorial's tips name buttons as its instructions do.
    said = TUTORIAL_ACTION.sub(lambda m: m.group(1).lower(), " ".join(tip.text.split()))
    return True, phrase([heading.text, said])


# ------------------------------------------------------------------ text entry
#
# Typing a new Fighter ID: "Please enter your Fighter ID." in white at (598,
# 409), and under it at (598, 482) the entry, a text field in the 0.27 grey
# holding what has been typed so far ("Kon"), both three levels under one
# panel; the description line says "Please enter text using the keyboard.
# <Back button>/ESCAPE Key: Cancel entry and close window". Before anything is
# typed the field is empty, and so not shown. Nothing is selected and typing
# selects nothing, so the prompt was never said and typing was silent.

TEXT_ENTRY_FOOTER = "Please enter text using the keyboard."
TEXT_ENTRY_PROMPTS = ("Please enter", "Please input")
ENTRY_PANEL_LEVEL = 3   # the prompt and the field share the object this far up
ENTRY_BELOW = 150       # the field sits at most this far under its prompt
CHARACTER_WORDS = {" ": "space", "-": "hyphen", "_": "underscore"}


def text_entry(items: list[TextItem]) -> tuple[str, str] | None:
    """The prompt and what has been typed so far, while typing into a field such as the Fighter ID."""
    shown = [it for it in items if it.shown]
    foot = footer(shown)
    if foot is None or not foot.text.strip().startswith(TEXT_ENTRY_FOOTER):
        return None
    placed = [it for it in shown if it is not foot and len(it.chain) > ENTRY_PANEL_LEVEL]
    for prompt in placed:
        if not prompt.text.strip().startswith(TEXT_ENTRY_PROMPTS):
            continue
        panel = prompt.chain[ENTRY_PANEL_LEVEL]
        below = sorted((it for it in placed if it is not prompt and it.chain[ENTRY_PANEL_LEVEL] == panel
                        and prompt.y < it.y <= prompt.y + ENTRY_BELOW), key=lambda it: it.y)
        return prompt.text.strip(), below[0].text if below else ""
    return None


def spoken_footer(text: str) -> str:
    """A description line as said: the keyboard entry's "/ESCAPE Key" after its button picture as "Escape key"."""
    return " ".join(re.sub(r"\s*/ESCAPE Key", " Escape key", text).split())


def character_words(char: str) -> str:
    """One typed character as said: "capital K", "o", "hyphen"."""
    if char in CHARACTER_WORDS:
        return CHARACTER_WORDS[char]
    return f"capital {char}" if char.isupper() else char


def typed_words(before: str, after: str) -> str:
    """What typing changed in a field: the characters added, or those deleted, or the whole new text."""
    if after.startswith(before):
        return ", ".join(character_words(c) for c in after[len(before):])
    if before.startswith(after):
        return ", ".join(character_words(c) for c in before[len(after):]) + " deleted"
    return entry_value_words(after)


def entry_value_words(value: str) -> str:
    """A field's whole text for the read key: "Kon, 3 characters: capital K, o, n", or "Empty"."""
    if not value:
        return "Empty"
    count = f"{len(value)} character{'' if len(value) == 1 else 's'}"
    return f"{value}, {count}: {', '.join(character_words(c) for c in value)}"


# ----------------------------------------------------------------- attack data
#
# Training with Attack Data on shows, for each player, a column of labels at
# y 195, "DAMAGE\nSTUN\nCOMBO\nDAMAGE SCALING\nATTACK LEVEL", its values beside
# it in one text, "57(+27)\n133(+63)\n2\n90%\nHIGH" (the total with the last
# hit's share, the combo count, the scaling, the level), then "Frame" and a
# text "7 (-4)". The left panel is x 98, 338, 497 and 621, the right 1152,
# 1457 and 1696. Player 1's attack values are the left panel's, but player 1's
# frames are the right readout (see `attack_data`). A log of play at thirty
# reads a second showed: the values change the moment a hit or a block lands,
# a blocked attack giving a combo of 0; the frame number counts down at sixty
# a second through each side's current action; the bracket is that side's
# frame advantage, the two mirrored; a side's frame text goes away when it has
# nothing running. So an attack is over, and its advantage final, once both
# counters stand at 0.

ATTACK_LABELS = "DAMAGE\nSTUN\nCOMBO\nDAMAGE SCALING\nATTACK LEVEL"
FRAME_LABEL = "Frame"
ATTACK_ROW = 4.0
BLOCK_ADVANTAGE_LIMIT = 15
_AMOUNT = re.compile(r"^(\d+)\s*\(\s*([+-]?\d+)\s*\)$")
_FRAME = re.compile(r"^(\d+)\s*\(\s*([+-]?\d+)\s*\)$")


@dataclass
class AttackData:
    """One player's attack data as Training shows it."""
    damage: int
    last_damage: int
    stun: int
    last_stun: int
    combo: int
    scaling: str
    level: str
    counter: int | None          # this side's frames left in its current action
    advantage: int | None        # this side's frame advantage
    other_counter: int | None    # the other side's frames left, None when it shows none

    @property
    def values(self) -> tuple:
        return (self.damage, self.last_damage, self.stun, self.last_stun, self.combo, self.scaling, self.level)


def _row_right_of(shown: list[TextItem], anchor: TextItem, limit: float) -> list[TextItem]:
    return sorted((it for it in shown if it is not anchor and abs(it.y - anchor.y) <= ATTACK_ROW
                   and anchor.x < it.x < limit), key=lambda it: it.x)


def attack_data(items: list[TextItem]) -> AttackData | None:
    """Player 1's attack data in Training, or None when it is not showing."""
    shown = [it for it in items if it.shown]
    labels = sorted((it for it in shown if it.text.strip() == ATTACK_LABELS), key=lambda it: it.x)
    if not labels or labels[0].x >= STAGE_WIDTH / 2:
        return None
    left = labels[0]
    row = _row_right_of(shown, left, STAGE_WIDTH / 2)
    values = next((it for it in row if it.text.count("\n") >= 4), None)
    if values is None:
        return None
    lines = [line.strip() for line in values.text.strip().split("\n")]
    damage, stun = _AMOUNT.match(lines[0]), _AMOUNT.match(lines[1])
    if damage is None or stun is None or not lines[2].isdigit():
        return None

    def frame_after(label: TextItem | None, limit: float):
        if label is None:
            return None
        text = next((it.text.strip() for it in _row_right_of(shown, label, limit)), "")
        return _FRAME.match(text)

    # Player 1's frames are the right-hand readout, though the left panel's
    # damage is theirs: only the right counter ran while player 1 moved alone,
    # and a light attack's hit left "(-4)" on the left and "(+4)" on the right.
    # Read the other way round, everything was said with its sign reversed.
    left_frame = next((it for it in row if it.text.strip() == FRAME_LABEL), None)
    right_frame = next((it for it in shown if it.text.strip() == FRAME_LABEL and it.x >= STAGE_WIDTH / 2
                        and abs(it.y - left.y) <= ATTACK_ROW), None)
    own, other = frame_after(right_frame, STAGE_WIDTH), frame_after(left_frame, STAGE_WIDTH / 2)
    return AttackData(int(damage.group(1)), int(damage.group(2)), int(stun.group(1)), int(stun.group(2)),
                      int(lines[2]), lines[3], lines[4] if len(lines) > 4 else "",
                      int(own.group(1)) if own else None, int(own.group(2)) if own else None,
                      int(other.group(1)) if other else None)


def advantage_words(advantage: int | None) -> str:
    if advantage is None:
        return ""
    return "even" if advantage == 0 else f"{'plus' if advantage > 0 else 'minus'} {abs(advantage)}"


def attack_summary(data: AttackData) -> str:
    """What an attack came to, said when it is over: "2 hits, 57 damage, plus 9", "Blocked, minus 2".

    A combo of 0 is a block, but not always: the log also had 33 damage, a
    combo of 0 and plus 52, which only a knockdown gives, so "Blocked" is said
    only while the advantage is within what a block leaves.
    """
    if data.combo:
        parts = [f"{data.combo} hit{'' if data.combo == 1 else 's'}", f"{data.damage} damage"]
    else:
        blocked = data.advantage is not None and abs(data.advantage) <= BLOCK_ADVANTAGE_LIMIT
        parts = (["Blocked"] if blocked else []) + ([f"{data.damage} damage"] if data.damage else [])
    advantage = advantage_words(data.advantage)
    return ", ".join(parts + ([advantage] if advantage else []))


def attack_details(data: AttackData) -> list[str]:
    """All of the attack data, for the read key."""
    out = [f"Combo {data.combo}", f"Damage {data.damage}, last hit {data.last_damage}",
           f"Stun {data.stun}, last hit {data.last_stun}", f"Damage scaling {data.scaling.replace('%', ' percent')}"]
    if data.level and data.level != "-":
        out.append(f"Attack level {data.level.lower()}")
    advantage = advantage_words(data.advantage)
    if advantage:
        out.append(f"Frame advantage {advantage}")
    return out


# -------------------------------------------------------------------- recording
#
# Recording the dummy in Training (Dummy Settings: Action Recording Settings,
# Record Wake-Up Actions, Record Guard Recovery Actions) goes back to the fight
# with a countdown at (802, 188), "Ready? 2.9", by tenths from the waiting time
# set ("Ready? {common1}" in the game's text). The same place then counts up
# the time recorded, "0.3", "0.5", a plain number. Logged recording wake-up
# actions on 2026-11-13: "Ready? 0.0" for a frame as it appears, then 2.9 down
# to 0.0, then the time recorded. None of it was said, so the user could not
# tell when to start. A plain number shows there in playback too, with the
# recording's playback info on, so it counts as recording only after a countdown.

_READY = re.compile(r"^Ready\?\s*(\d+(?:\.\d+)?)$")
_CLOCK = re.compile(r"^\d+(?:\.\d+)?$")
RECORD_CLOCK_TOLERANCE = 3.0


def is_record_countdown(text: str) -> bool:
    return _READY.match(text.strip()) is not None


def record_countdown(items: list[TextItem]) -> tuple[float, tuple[float, float]] | None:
    """The countdown before recording starts: seconds left, and where it shows."""
    for it in items:
        if it.shown:
            match = _READY.match(it.text.strip())
            if match:
                return float(match.group(1)), (it.x, it.y)
    return None


def record_clock(items: list[TextItem], at: tuple[float, float]) -> float | None:
    """The time recorded so far, shown where the countdown was, or None."""
    for it in items:
        if (it.shown and abs(it.x - at[0]) <= RECORD_CLOCK_TOLERANCE
                and abs(it.y - at[1]) <= RECORD_CLOCK_TOLERANCE and _CLOCK.match(it.text.strip())):
            return float(it.text.strip())
    return None


# ----------------------------------------------------------- controller setting
#
# Training's Controller Setting lists fourteen actions (x 804 from y 199, 44
# apart) with each one's button drawn as a controller picture beside it, and
# no text for the button, so only the action was said. The pictures' names
# sit in script objects of a class ButtonConfig, but those are filled when
# the screen opens and do not follow edits, and the picture loaders point one
# row ahead. What does follow edits is the screen's own game object,
# WSKeyConfigGFxPlayer: at +0x477 it keeps the layout being edited, fifteen
# bytes and a controller type byte, and at +0x467 the layout the screen opened
# with, which Restore Previous Settings goes back to. Found on 2026-09-14 by
# searching all memory for the layout the user had just made (Throw on left
# bumper, Button Combo 3 emptied); the profile's own copy changes only when the
# screen is left. A byte per action in the game's order LP, MP, LK, MK, three
# punches, HP, three kicks, HK, LP+LK, MP+MK, HP+HK, LP+MP, LK+MK, MK+HP, MP+LK,
# each the button's number, 17 for none. The rows' actions came from the
# ButtonConfig objects, which name each row's action code.

CONTROLLER_HEADING = "Controller Type"
CONTROLLER_ROWS = {
    "Light Punch": 0, "Medium Punch": 1, "Hard Punch": 5, "Light Kick": 2, "Medium Kick": 3, "Hard Kick": 7,
    "Throw": 8, "V-Skill": 9, "V-Trigger": 10, "V-Shift": 13,
    "Button Combo 1": 11, "Button Combo 2": 12, "Button Combo 3": 4, "Button Combo 4": 6,
}
BUTTON_NONE = buttons.NONE
BUTTON_UNASSIGNED = 17
KEY_CONFIG_FUNCTIONS = 15


def on_controller_setting(items: list[TextItem]) -> bool:
    shown = {it.text.strip() for it in items if it.shown}
    return CONTROLLER_HEADING in shown and sum(label in shown for label in CONTROLLER_ROWS) >= 10


def key_config_valid(config: bytes | None) -> bool:
    """Fifteen button numbers, each a button or none, and a controller type."""
    return (config is not None and len(config) >= KEY_CONFIG_FUNCTIONS + 1
            and all(b <= BUTTON_UNASSIGNED for b in config[:KEY_CONFIG_FUNCTIONS]) and config[KEY_CONFIG_FUNCTIONS] <= 3)


def button_words(number: int) -> str:
    """A pad key number in the naming style chosen with Alt B: Xbox, PlayStation or keyboard."""
    return buttons.name(number)


def mark_controller_buttons(items: list[TextItem], config: bytes | None) -> None:
    """Note each Controller Setting row's button on its label, from the layout being edited.

    Button Preview's only text is its close hint, so the whole layout is noted
    on that, for `preview_summary` to say.
    """
    if not key_config_valid(config):
        return
    for it in items:
        index = CONTROLLER_ROWS.get(it.text.strip())
        if it.shown and index is not None:
            it.note = button_words(config[index])
        elif it.shown and it.text.strip() == PREVIEW_CLOSE:
            it.note = layout_sentence(config)


# Button Preview draws the controller with each button's action as pictures;
# its only text is "<B picture> Hold to close", over Controller Setting. The
# user did not want the whole layout said on opening, but each button's action
# as it is pressed, which `pads.PressWatcher` reads from Windows and
# `press_words` puts into words. Alt R says the whole layout, button by button,
# in the order the buttons sit on a pad or stick: the top row X, Y, right
# bumper, left bumper, then the bottom row A, B, right trigger, left trigger,
# then the rest. The button combos are said by what they press, since their
# names on the Controller Setting rows do not say.
PREVIEW_CLOSE = "Hold to close"
PREVIEW_HINT = "Button Preview. Press a button to hear what it does. Hold {close} to close."
PREVIEW_ORDER = (4, 5, 9, 8, 6, 7, 11, 10, 12, 13, 14, 15, 0, 1, 2, 3)
ACTION_WORDS = ("light punch", "medium punch", "light kick", "medium kick", "all three punches", "heavy punch",
                "all three kicks", "heavy kick", "throw", "V-Skill", "V-Trigger", "light punch plus medium punch",
                "light kick plus medium kick", "V-Shift", "medium punch plus light kick")
CLOSE_BUTTON = 7   # B, which the hint's picture shows


def _close_words() -> str:
    return "Escape" if buttons.style() == "keyboard" else button_words(CLOSE_BUTTON)


def button_actions(config: bytes) -> dict[int, list[str]]:
    actions: dict[int, list[str]] = defaultdict(list)
    for index in range(KEY_CONFIG_FUNCTIONS):
        if config[index] != BUTTON_UNASSIGNED:
            actions[config[index]].append(ACTION_WORDS[index])
    return actions


def layout_sentence(config: bytes) -> str:
    """"X, light punch. Y, medium punch. ..." for every button with an action, then how to close."""
    actions = button_actions(config)
    parts = [f"{button_words(number)}, {' and '.join(actions[number])}" for number in PREVIEW_ORDER if number in actions]
    return ". ".join(["Button Preview"] + parts + [f"Hold {_close_words()} to close"]) + "."


def press_words(number: int, config: bytes | None) -> str:
    """What pressing a button does in the layout: "light punch", or "Start, no action"."""
    if number in DIRECTION_NUMBERS:
        return button_words(number)
    actions = button_actions(config).get(number) if key_config_valid(config) else None
    return " and ".join(actions) if actions else f"{button_words(number)}, no action"


DIRECTION_NUMBERS = (0, 1, 2, 3)


# Options' Keyboard Settings lists sixteen keys in a column (x 796, from y 109,
# about 42 apart, half transparent) beside pictures of the controller buttons
# they stand for, over "Redo keyboard mapping" and "Close", the only things
# selectable. Only those two were said. The keys go in the order of the button
# pictures the screen loads: up, down, right, left, A, B, X, Y, right bumper,
# left bumper, right trigger, left trigger, right and left stick press, Start,
# Back; with the user's bindings that is W, S, D, A, B, N, G, H, J, K, M, comma,
# slash, period, Enter, Escape, which agrees with Input2.ini. Alt R says each
# key with what its button does in the saved controller layout.
KEYBOARD_TITLE = "Keyboard Settings"
KEYBOARD_REDO = "Redo keyboard mapping"
KEYBOARD_ROW_BUTTONS = (0, 1, 3, 2, 6, 7, 4, 5, 9, 8, 11, 10, 13, 12, 14, 15)
KEYBOARD_COLUMN_X = 796.0
KEY_WORDS = {",": "comma", ".": "period", "/": "slash", ";": "semicolon", "'": "apostrophe", "-": "hyphen",
             "=": "equals", "[": "left bracket", "]": "right bracket", "\\": "backslash", "`": "grave"}
KEYBOARD_HINT = "Press Alt R to hear which key does what."

# Redo keyboard mapping asks "Press the key to be assigned to {button_A}." and
# "... to {CMD_8}. (You can press Up/Down/Left/Right to skip.)", from the
# game's text. The direction pictures already have words; the button pictures
# are silent elsewhere (controller hints), so in a text about assigning they
# are marked with the button's number and the session fills in the button and
# what it does in the saved layout: "the A button, light kick".
ASSIGN_WORD = "assign"
PAD_PICTURES = {"button_a": 6, "button_b": 7, "button_x": 4, "button_y": 5, "button_lb": 8, "button_rb": 9,
                "button_lt": 10, "button_rt": 11, "button_ls": 12, "button_rs": 13, "button_start": 14,
                "button_back": 15, "button_up": 0, "button_down": 1, "button_left": 2, "button_right": 3}
PAD_MARK_OPEN, PAD_MARK_CLOSE = "\x02", "\x03"
_PAD_MARK = re.compile(f"{PAD_MARK_OPEN}(\\d+){PAD_MARK_CLOSE}")


def pad_button_phrase(number: int, layout: bytes | None) -> str:
    """"the A button, light kick"; "up"; "the Start button"."""
    if number in DIRECTION_NUMBERS:
        return buttons.XBOX[number]
    name = f"the {buttons.XBOX.get(number, f'button {number}')} button"
    actions = button_actions(layout).get(number) if key_config_valid(layout) else None
    return f"{name}, {' and '.join(actions)}" if actions else name


KEYBOARD_PROMPT = "Press the key to be assigned to"
KEYBOARD_SKIP = re.compile(r"\s*\(You can press [^)]*to skip\.\)")
KEYBOARD_UNSET = "-"


def keyboard_prompt(items: list[TextItem]) -> str | None:
    """Redo keyboard mapping's current instruction, from the description line.

    Each step lights the row being assigned, showing only "-" until a key is
    pressed, and puts the instruction where a menu's description goes, so
    nothing that a move says was the instruction.
    """
    foot = footer([it for it in items if it.shown])
    text = " ".join(foot.text.split()) if foot is not None else ""
    return re.sub(r"\s+([.,])", r"\1", text) if text.startswith(KEYBOARD_PROMPT) else None


# The game's instructions do not match the rows it fills. It fills the rows in
# order, up, down, right, left, ..., right bumper, left bumper, right trigger,
# while its pictures go up, down, left, right, ..., right bumper, right
# trigger, left bumper. So a key pressed for the left arrow went to right, and
# one pressed for the right trigger went to the left bumper. On 2026-09-15 the
# user found D moving left after pressing it for "forward", and Training's Key
# Display gave A right, D left, M all three punches and K heavy kick for keys
# pressed at the left, right, right trigger and left bumper steps. The lit row
# is the truth, so each step is named by it.


def keyboard_step(items: list[TextItem]) -> int | None:
    """The pad button Redo keyboard mapping is filling now: the lit row's."""
    column = sorted((it for it in items if it.shown and abs(it.x - KEYBOARD_COLUMN_X) < 3
                     and len(it.text.strip()) <= 12), key=lambda it: it.y)
    if len(column) != len(KEYBOARD_ROW_BUTTONS):
        return None
    lit = [n for n, it in enumerate(column) if it.selected]
    return KEYBOARD_ROW_BUTTONS[lit[0]] if len(lit) == 1 else None


def name_keyboard_step(items: list[TextItem], layout: bytes | None) -> None:
    """Make Redo keyboard mapping's instruction name the row being filled, not the game's picture."""
    foot = footer([it for it in items if it.shown])
    number = keyboard_step(items)
    if foot is None or number is None or not foot.text.strip().startswith(KEYBOARD_PROMPT):
        return
    skip = KEYBOARD_SKIP.search(foot.text)
    foot.text = f"{KEYBOARD_PROMPT} {pad_button_phrase(number, layout)}." + (skip.group(0) if skip else "")


def keyboard_prompt_words(prompt: str, with_skip: bool) -> str:
    return prompt if with_skip else KEYBOARD_SKIP.sub("", prompt).strip()


def key_words(key: str) -> str:
    return KEY_WORDS.get(key, key)


def fill_pad_marks(items: list[TextItem], layout: bytes | None) -> None:
    """Put marked button pictures into words, with what each does in the layout."""
    for it in items:
        if PAD_MARK_OPEN in it.text:
            said = " ".join(_PAD_MARK.sub(lambda m: f" {pad_button_phrase(int(m.group(1)), layout)} ", it.text).split())
            it.text = re.sub(r"\s+([.,!?)])", r"\1", said)


def keyboard_rows(items: list[TextItem]) -> list[str]:
    """The keys Keyboard Settings lists, top to bottom, while it shows."""
    shown = [it for it in items if it.shown]
    if not any(it.text.strip() == KEYBOARD_REDO for it in shown):
        return []
    column = sorted((it for it in shown if abs(it.x - KEYBOARD_COLUMN_X) < 3 and len(it.text.strip()) <= 12),
                    key=lambda it: it.y)
    return [it.text.strip() for it in column] if len(column) == len(KEYBOARD_ROW_BUTTONS) else []


def keyboard_details(items: list[TextItem], layout: bytes | None) -> list[str]:
    """Each listed key and what it does: "W, up", "B, light kick", "slash, right stick press"."""
    keys = keyboard_rows(items)
    actions = button_actions(layout) if key_config_valid(layout) else {}
    out = [KEYBOARD_TITLE] if keys else []
    for key, number in zip(keys, KEYBOARD_ROW_BUTTONS):
        if number in actions:
            does = " and ".join(actions[number])
        elif number in (4, 5, 6, 7):
            does = f"the {buttons.XBOX[number]} button"
        else:
            does = buttons.XBOX.get(number, "")
        out.append(f"{KEY_WORDS.get(key, key)}, {does}")
    return out


def preview_open(items: list[TextItem]) -> bool:
    return any(it.shown and it.text.strip() == PREVIEW_CLOSE for it in items)


def preview_hint() -> str:
    return PREVIEW_HINT.format(close=_close_words())


def preview_summary(items: list[TextItem]) -> str | None:
    """Button Preview's layout sentence, for the read key, once the layout has been read."""
    hint = next((it for it in items if it.shown and it.text.strip() == PREVIEW_CLOSE), None)
    return hint.note if hint is not None and hint.note else None


# ---------------------------------------------------------------------- toasts
#
# The game's short messages all appear at one place, the foot of the screen's
# left side, and go again after a few seconds: "Your selection is currently
# unavailable." when choosing Special in the shop or a locked story setting,
# "[SFI Ryu] has been added to the Gallery.", "ZEKU: Received 5000 EXP.", "...
# has begun! Check it out from "Challenge" >> "Missions."". Nothing is selected
# by them, so none was ever said; pressing X on Special seemed to do nothing.
# Every text logged at that place was one of these, or a trial's "Restart
# Battle", which its own rule answers by reading the combo again.

TOAST_AT = (95.0, 900.0)
TOAST_TOLERANCE = 3.0
TOAST_UNSAID = ("Restart Battle",)


def toast(items: list[TextItem]) -> str | None:
    """The game's short message showing now, such as "Your selection is currently unavailable."."""
    for it in items:
        if (it.shown and not it.selected and abs(it.x - TOAST_AT[0]) <= TOAST_TOLERANCE
                and abs(it.y - TOAST_AT[1]) <= TOAST_TOLERANCE):
            text = " ".join(it.text.split())
            if text and text not in TOAST_UNSAID:
                return _counted(text)
    return None


PATH_STORY_MIN = 60


def path_story(items: list[TextItem]) -> list[str]:
    """The story of the path you are on in Arcade's path select, line by line, for the read key.

    Beside the paths is the chosen one's story: "Launched in August 1987, ...",
    "Story Chronological Order: 1", "A young Ryu and Ken test ...". It is the
    longest text in the paths' movie that is not selected. Moving says only
    the path; the user asked for the story on the read key.
    """
    shown = [it for it in items if it.shown]
    if not any(it.text.strip().startswith(PATH_SELECT_PROMPT) for it in shown):
        return []
    chosen = next((it for it in shown if it.highlighted and it.chain), None)
    if chosen is None:
        return []
    stories = [it for it in shown if not it.selected and it.chain and it.chain[-1] == chosen.chain[-1]
               and len(it.text.strip()) >= PATH_STORY_MIN]
    if not stories:
        return []
    story = max(stories, key=lambda it: len(it.text))
    return [line.strip() for line in story.text.splitlines() if line.strip()]


def screen_summary(items: list[TextItem], health: str | None = None,
                   me: str | None = None, side: int = 0) -> tuple[bool, str | None]:
    """For screens read as one sentence rather than by what is selected.

    Whether this is one, and the sentence once all of it is showing: the
    result screen after a match, the VS screen before one, the caption
    of an Arcade ending, a tips screen and a demonstration's page. Arcade's
    result screen before the final stage offers one opponent and no choice,
    and says "FINAL STAGE"; its card, gold, follows (`_show_final_opponent`).
    """
    if on_results(items):
        summary = result_summary(items) or online_result_summary(items)
        if summary is None:
            final = any(it.shown and it.text.strip() == ARCADE_FINAL_STAGE for it in items)
            said = [s for s in (arcade_result_summary(items), ARCADE_FINAL_STAGE if final else None) if s]
            summary = phrase(said) if said else None
        return True, summary
    tips, summary = tips_screen(items)
    if tips:
        return True, summary
    summary = fortune_result(items) or tournament_details(items)
    if summary is not None:
        return True, summary
    # The online result screen is tried here as well as under `on_results`,
    # since that rule wants the heading and the outcome in one movie and
    # this screen is read whether or not it is built that way.
    summary = (match_banner(items) or online_result_summary(items) or arcade_result_summary(items)
               or versus_summary(items, me, side) or survival_summary(items, health)
               or survival_result_summary(items) or ending_summary(items)
               or trial_summary(items) or status_line(items)
               or demonstration_page(items) or tutorial_instruction(items))
    return summary is not None, summary


def _compose(outer, inner):
    """Affine (sx, shx, tx, shy, sy, ty) products: apply inner, then outer."""
    a, b = outer, inner
    return (
        a[0] * b[0] + a[1] * b[3],
        a[0] * b[1] + a[1] * b[4],
        a[0] * b[2] + a[1] * b[5] + a[2],
        a[3] * b[0] + a[4] * b[3],
        a[3] * b[1] + a[4] * b[4],
        a[3] * b[2] + a[4] * b[5] + a[5],
    )


class ScaleformText:
    """Reads the text fields of every Scaleform movie the game has open."""

    def __init__(self, pm: ProcessMemory, module_base: int) -> None:
        self.pm = pm
        self.module_base = module_base
        # Scaleform's own blocks, from the last walk of the address space.
        # Sweeping every page takes a third of a second and walking the address
        # space a tenth, nearly all of a read. Scaleform's blocks take thirty
        # thousandths. Sweeping only the pages that already held text is faster
        # still, and was tried: a prompt draws each newly selected answer in a
        # new text field, often in a block that held none, and the answer was
        # heard a second late.
        self._scaleform_pages = None
        # Free stretches of address space at the last walk, where Scaleform's
        # next blocks will be; see `_probe_gaps`. The lock keeps a walk and a
        # probe from each replacing the block list with one lacking the other's.
        self._gaps: list[list[int]] = []
        self._pages_lock = threading.Lock()
        self.pages_refreshed_at = 0.0   # time.monotonic() of the last walk for blocks
        # Regions outside the usual heap pages where a wide sweep has found text
        # showing, read alongside them from then on. See `wide_sweep`.
        self.extra_pages: list = []
        # Picture grids under the movies showing text, found by walking the
        # display tree, which is too slow to do on every read. Only the
        # selected tile is checked each read.
        self._grids: dict[int, list[int]] = {}
        self._text_grids: set[int] = set()   # grids seen holding text, never pictures
        # Each picture grid's cursor tile and the name beside it, at the last read.
        self._grid_pairs: dict[int, tuple[int, str]] = {}
        # Controller buttons drawn in a text, by DocView: (pad key number, the words after it).
        self.hint_buttons: dict[int, tuple[tuple[int, str], ...]] = {}
        self._pads: list[tuple[int, str]] = []
        self._roots: set[int] = set()
        # Pictures inside text with no words yet, by image name, for the log.
        self.unknown_pictures: set[str] = set()
        # Rows looked through for a slider and found holding none, with when.
        self._slider_misses: dict[int, float] = {}
        # Whether the last read was the Home screen, where flag tiles are looked
        # for in grids too small or too gappy for the usual rule.
        self.on_home_screen = False
        # Render nodes and parents already read in this pass of `items`, per
        # thread. Every text under a list's rows shares their parents, and
        # reading each parent again for each text cost Survival's fighter list,
        # with 260 texts, twice the main menu's time.
        self._pass = threading.local()
        # Instance names by object and name handle; see `object_name`.
        self._names: dict[tuple[int, int], str | None] = {}
        # The block sizes quick reads sweep, and those learnt from a full
        # search during this session, for the log; see `TEXT_BLOCK_SIZES`.
        self.text_block_sizes: set[int] = set(TEXT_BLOCK_SIZES)
        self.learned_block_sizes: set[int] = set()
        # Set when a quick read finds the selection changed, to walk for
        # blocks without waiting out PAGE_REFRESH; and that selection.
        self._refresh_now = threading.Event()
        self._last_selected: tuple = ()

    # ------------------------------------------------------------- discovery
    def keep_pages_current(self, stop: threading.Event, interval: float = PAGE_REFRESH) -> None:
        """Refresh the block list on a background thread until `stop` is set.

        Anything polling with quick reads needs this. Without it, a screen
        opened after the first read has its text in blocks the list never
        learns about, and reads as next to nothing: the first stage grid
        recording caught Battle Settings as seven lines of header.
        """
        def run():
            grids_due = 0.0
            while not stop.is_set():
                try:
                    self.refresh_pages()
                    # A walk brought forward by a move is for blocks only:
                    # the grid walk keeps its own pace.
                    if time.monotonic() >= grids_due:
                        self.refresh_grids()
                        grids_due = time.monotonic() + interval
                except Exception as exc:  # the game closing, most likely
                    print(f"page refresh failed: {exc}")
                if self._refresh_now.wait(interval):
                    gap = self.pages_refreshed_at + PAGE_REFRESH_SOON - time.monotonic()
                    if gap > 0:
                        stop.wait(gap)
                self._refresh_now.clear()

        self.refresh_pages()
        threading.Thread(target=run, daemon=True).start()

    def refresh_soon(self) -> None:
        """Have `keep_pages_current` walk for blocks now rather than at its next turn."""
        self._refresh_now.set()

    def refresh_grids(self) -> None:
        """Walk the display tree under the movies last seen showing text for picture grids."""
        self._grids = find_grids(self.children, set(self._roots), tiles_of=self._tiles_of)
        # Forget grids that have gone, so a new object at a reused address is
        # not taken for a list it happens to share an address with.
        self._text_grids &= set(self._grids)

    def refresh_pages(self) -> None:
        """Walk the address space for Scaleform's blocks, for quick reads to sweep,
        and note the free stretches a new block would be taken from."""
        regions, gaps = self.pm.regions_and_gaps(HEAP_PAGE_LIMIT, SCALEFORM_CHUNK + SCALEFORM_EXTRA)
        pages = [r for r in regions if r.protect == PAGE_READWRITE and _block_shaped(r.size)]
        with self._pages_lock:
            self._scaleform_pages, self._gaps = pages, gaps
            self.pages_refreshed_at = time.monotonic()

    def quick_pages(self) -> list:
        """Scaleform's blocks of the sizes text has been found in, for a quick read to sweep."""
        return [page for page in self._scaleform_pages or [] if page.size in self.text_block_sizes]

    def _learn_block_sizes(self, pages: list, docviews: list[int]) -> None:
        """Note any block size a full search found text in that quick reads leave out."""
        ordered = sorted((page for page in pages if _block_shaped(page.size)), key=lambda page: page.base)
        starts = [page.base for page in ordered]
        for docview in docviews:
            at = bisect.bisect_right(starts, docview) - 1
            if at < 0 or docview >= ordered[at].base + ordered[at].size:
                continue
            size = ordered[at].size
            if size not in self.text_block_sizes:
                self.text_block_sizes.add(size)
                self.learned_block_sizes.add(size)

    def _probe_gaps(self) -> None:
        """Take up blocks Scaleform has made since the last walk, from where they must be.

        Each block is an allocation of its own, 68 KB in a 128 KB stretch of
        address space, and a new one is placed in space the last walk found
        free. Going through each such stretch, one query per region in it,
        takes about 3 ms where a walk takes 76, so every quick read does it:
        the row a fighter list builds on a move is read the moment it is
        there (2026-09-30), rather than at the next walk. A stretch is gone
        through to its end, since Windows can leave free space between new
        blocks: stopping at the first, 32 of 418 new blocks waited for a walk.
        The next look starts at the first free space left big enough for one.
        """
        with self._pages_lock:
            gaps, pages = self._gaps, self._scaleform_pages
            if not gaps or pages is None:
                return
            known = {page.base for page in pages}
            found = []
            for gap in gaps:
                at, still_free = gap[0], None
                while at < gap[1]:
                    region = self.pm.query(at)
                    if region is None:
                        break
                    base, size, state, protect = region
                    # A block leaves the rest of its 128 KB free but too small to use.
                    if state == MEM_FREE and size >= SCALEFORM_CHUNK + SCALEFORM_EXTRA:
                        if still_free is None:
                            still_free = base
                    elif (state == MEM_COMMIT and protect == PAGE_READWRITE and _block_shaped(size)
                            and base not in known):
                        found.append(Region(base, size, protect))
                        known.add(base)
                    at = max(base + size, at + 1)
                gap[0] = gap[1] if still_free is None else max(still_free, gap[0])
            if found:
                self._scaleform_pages = pages + found
            self._gaps = [gap for gap in gaps if gap[0] < gap[1]]

    def wide_sweep(self, stop: threading.Event | None = None) -> list[tuple]:
        """DocViews in readable regions the usual search skips, with their regions.

        The usual search reads only small read-write pages, since that is where
        Scaleform's text has always been. Returning to stage select from
        character select left both quick and full reads finding nothing for
        most of a minute while the screen showed text, so this looks everywhere
        else: every readable region of any size or protection. It takes
        several seconds, so it is for a background thread.
        """
        usual = {(page.base, page.size) for page in self.heap_pages()}
        found = []
        for region in self.pm.regions(1 << 31):
            if stop is not None and stop.is_set():
                break
            if (region.base, region.size) in usual:
                continue
            views = self.docviews([region])
            if views:
                found.append((region, views))
        return found

    def heap_pages(self):
        return [
            r
            for r in self.pm.regions(HEAP_PAGE_LIMIT)
            if r.protect == PAGE_READWRITE and r.size <= HEAP_PAGE_LIMIT
        ]

    def docviews(self, pages=None) -> list[int]:
        want = np.uint64(self.module_base + DOCVIEW_VTABLE)
        found = []
        for r in pages if pages is not None else self.heap_pages():
            buf = self.pm.read(r.base, r.size)
            if not buf:
                continue
            words = np.frombuffer(buf[: len(buf) // 8 * 8], "<u8")
            found.extend(r.base + int(i) * 8 for i in np.flatnonzero(words == want))
        return found

    # ------------------------------------------------------------------ text
    def field_text(self, docview: int, styled: int | None = None) -> str | None:
        """The field's text. `styled` is its StyledText when the caller has read it already.

        Each piece that sits side by side in memory is taken in one read: the
        StyledText's function table, paragraph array and count, then the
        array. A field took ten reads before, and a long list holds hundreds.
        """
        if styled is None:
            styled = self.pm.ptr(docview + DOCVIEW_TEXT)
        head = self.pm.read(styled, TEXT_PARAGRAPH_COUNT + 8) if styled else None
        if not head or len(head) < TEXT_PARAGRAPH_COUNT + 8:
            return None
        if struct.unpack_from("<Q", head)[0] != self.module_base + STYLED_TEXT_VTABLE:
            return None
        data = struct.unpack_from("<Q", head, TEXT_PARAGRAPHS)[0]
        count = struct.unpack_from("<Q", head, TEXT_PARAGRAPH_COUNT)[0]
        if count > MAX_PARAGRAPHS or (count and not data):
            return None
        array = self.pm.read(data, count * 8) if count else b""
        paras = struct.unpack_from(f"<{len(array or b'') // 8}Q", array or b"")
        parts = []
        self._pads = []
        for para in paras:
            if not para:
                continue
            head = self.pm.read(para, PARAGRAPH_RUN_COUNT + 8)
            if not head:
                continue
            chars, size = struct.unpack_from("<QQ", head, PARAGRAPH_CHARS)
            if not chars or not size or size > MAX_PARAGRAPH_CHARS:
                continue
            raw = self.pm.read(chars, size * 2)
            if not raw:
                continue
            text = raw.decode("utf-16-le", "replace")
            # A paragraph ends in its terminator, a null or a carriage return,
            # with no null before it: all 195 in a live read did. One read
            # while the game writes it holds stale heap pointers instead,
            # which decode as stray CJK with nulls among them, "萸㼘" before
            # "Halloween Event" on the main menu's banner (2026-10-03), the
            # whole menu read as its panel. The field waits for the next read.
            if text[size - 1 : size] not in PARAGRAPH_ENDS or "\0" in text[: size - 1]:
                return None
            runs, run_count = struct.unpack_from("<QQ", head, PARAGRAPH_RUNS)
            if runs and 1 < run_count <= min(size + 1, MAX_RUNS):
                text = self._with_pictures(text, runs, run_count)
            elif runs and run_count == 1 and size <= LONE_PICTURE_SIZE:
                self._lone_pad(runs)
            parts.append(text.rstrip("\0"))
        if self._pads:
            self.hint_buttons[docview] = tuple(self._pads)
        else:
            self.hint_buttons.pop(docview, None)
        # Scaleform ends a paragraph with a carriage return.
        return "\n".join(p.rstrip("\r") for p in parts)

    def _lone_pad(self, runs: int) -> None:
        """A controller button's picture alone in its field, as Fight Request's Start, noted
        with no words; `_lend_lone_buttons` gives it the words beside it."""
        raw = self.pm.read(runs, RUN_STRIDE)
        if not raw:
            return
        _start, _length, fmt = struct.unpack_from("<QQQ", raw)
        desc = self.pm.ptr(fmt + FORMAT_IMAGE) if fmt else None
        name = self._picture_name(desc) if desc else None
        if name in PAD_PICTURES:
            self._pads.append((PAD_PICTURES[name], ""))

    def _lend_lone_buttons(self, every: list[TextItem]) -> None:
        """A button drawn alone beside its words, Fight Request's, becomes those words' button."""
        for lone in every:
            if not lone.buttons or lone.text.strip() or len(lone.chain) <= LONE_PICTURE_HOLDER:
                continue
            holder = lone.chain[LONE_PICTURE_HOLDER]
            words = next((it for it in every if it is not lone and it.shown and not it.buttons
                          and holder in it.chain), None)
            if words is not None:
                words.buttons = tuple((number, " ".join(words.text.split())) for number, _label in lone.buttons)

    def _picture_name(self, desc: int) -> str | None:
        """"punch_h" for a picture drawn from "img:///Game/CommonAsset/TaggedImages/punch_h.punch_h"."""
        tagged = self.pm.u64(desc + IMAGE_URL)
        if not tagged:
            return None
        data = tagged & ~3
        size = (self.pm.u64(data + STRING_SIZE) or 0) & 0x7FFFFFFFFFFFFFFF
        if not 0 < size <= MAX_PARAGRAPH_CHARS:
            return None
        raw = self.pm.read(data + STRING_CHARS, size)
        if not raw:
            return None
        return raw.decode("ascii", "replace").rsplit("/", 1)[-1].split(".", 1)[0]

    def _with_pictures(self, text: str, runs: int, count: int) -> str:
        """The paragraph with its known pictures put into words, others left as the game's spaces."""
        raw = self.pm.read(runs, count * RUN_STRIDE)
        if not raw:
            return text
        pieces: list[tuple[str, str]] = []
        found = icons = False
        pads: list[tuple[int, int]] = []   # a controller button's picture: where, and which
        for i in range(count):
            start, length, fmt = struct.unpack_from("<QQQ", raw, i * RUN_STRIDE)
            if start >= len(text) or not length:
                continue
            chunk = text[start:start + length]
            desc = self.pm.ptr(fmt + FORMAT_IMAGE) if fmt else None
            name = self._picture_name(desc) if desc else None
            if name is None:
                pieces.append(("text", chunk))
                continue
            if name in PAD_PICTURES:
                pads.append((start, PAD_PICTURES[name]))
            if name in ICON_WORDS:
                icons = True
                pieces.append(("text", f" {ICON_WORDS[name]} {chunk[1:]}"))
                continue
            if name in PAD_PICTURES and ASSIGN_WORD in text.lower():
                # Keyboard mapping's "Press the key to be assigned to <A button
                # picture>.": marked with the button's number, for the session
                # to put into words with what it does (`fill_pad_marks`).
                icons = True
                pieces.append(("text", f"{PAD_MARK_OPEN}{PAD_PICTURES[name]}{PAD_MARK_CLOSE}{chunk[1:]}"))
                continue
            if len(name) == 3 and name.isupper() and (name == COUNTRY_OTHER or name in country_names()):
                # A flag before a Fighter ID, as on the change's confirmation:
                # " Player123" drawn after the United States flag.
                icons = True
                pieces.append(("text", f"{country_name(name)}, {chunk[1:]}"))
                continue
            if input_words(name) is None:
                if name not in SILENT_PICTURES and not name.startswith(SILENT_PICTURE_PREFIXES):
                    self.unknown_pictures.add(name)
                pieces.append(("text", chunk))
                continue
            found = True
            pieces.append(("picture", name))
            if chunk[1:]:
                pieces.append(("text", chunk[1:]))
        # Each controller button's picture with the words after it, up to the
        # next: a hint such as the replay's "<L1> Previous Scene <R1> Change
        # Playback Speed <Options> Pause", for `button_hint_words`.
        for k, (at, number) in enumerate(pads):
            end = pads[k + 1][0] if k + 1 < len(pads) else len(text)
            label = " ".join(text[at + 1:end].replace("\0", "").split()).lstrip(": ").strip()
            self._pads.append((number, label))
        if found:
            text = describe_inputs(pieces)
        elif icons:
            text = "".join(value for _kind, value in pieces)
        return _icon_amounts(text) if icons else text

    # ------------------------------------------------------------- placement
    def _node(self, obj: int):
        """An object's transform, colour multiplier and flag word, read once per pass of `items`."""
        nodes = getattr(self._pass, "nodes", None)
        if nodes is None:
            return self._read_node(obj)[0]
        if obj not in nodes:
            nodes[obj], self._pass.parents[obj], self._pass.handles[obj] = self._read_node(obj)
        return nodes[obj]

    def object_name(self, obj: int) -> str | None:
        """The instance name the interface gives a display object, or None.

        "moneyLabelElement" holds the header's Fight Money total, "reward" a
        mission's reward: a number's meaning that the screen shows only as a
        picture beside it. The name handle comes with the node's read in a
        pass of `items`, and each name is kept, so a screen already seen
        costs nothing more.
        """
        handles = getattr(self._pass, "handles", None)
        if handles is None:
            handle = self.pm.ptr(obj + DISPLAY_NAME)
        else:
            if obj not in handles:
                self._node(obj)
            handle = handles.get(obj)
        if not handle:
            return None
        key = (obj, handle)
        if key in self._names:
            return self._names.get(key)   # the wide sweep's thread may clear it between
        if len(self._names) > NAME_CACHE_LIMIT:
            self._names.clear()
        node = self.pm.ptr(handle + NAME_HANDLE_NAME)
        data = self.pm.ptr(node) if node else None
        raw = (self.pm.read(data, MAX_NAME) or b"") if data else b""
        name = raw.split(b"\0", 1)[0]
        found = (name.decode("ascii") if name and len(name) < len(raw)
                 and all(32 < c < 127 for c in name) else None)
        self._names[key] = found
        return found

    def _parent(self, obj: int) -> int | None:
        """The object above `obj`, read with its node in a pass of `items`."""
        parents = getattr(self._pass, "parents", None)
        if parents is None:
            return self.pm.ptr(obj + DISPLAY_PARENT)
        if obj not in parents:
            self._node(obj)
        return parents[obj]

    def _read_node(self, obj: int):
        """An object's render node, as (transform, colour multiplier, flag word), and its parent.

        A zero alpha on a node whose bounds are empty does not count. The
        Arcade opponent cards sat under such a node for minutes while plainly
        on screen, as did the main menu's entries at the start of one
        recording and a row of the menu music list in another; every text a
        node like that hid, in 667 records, was showing in the screenshot. A
        node really faded out keeps its bounds.

        The parent, the render node's entry and the name handle sit close
        together and are taken in one read; the handle is the third value
        returned, for `object_name`.
        """
        span = DISPLAY_NAME + 8 - DISPLAY_PARENT
        links = self.pm.read(obj + DISPLAY_PARENT, span)
        if not links or len(links) < span:
            return None, None, None
        parent = struct.unpack_from("<Q", links)[0]
        entry = struct.unpack_from("<Q", links, DISPLAY_RENDER_NODE - DISPLAY_PARENT)[0]
        handle = struct.unpack_from("<Q", links, DISPLAY_NAME - DISPLAY_PARENT)[0]
        data = self.pm.ptr(entry + RENDER_NODE_DATA) if entry else None
        raw = self.pm.read(data, NODE_BOUNDS + 0x20) if data else None
        if not raw:
            return None, parent, handle
        flags = struct.unpack_from("<H", raw, NODE_FLAGS)[0]
        m = struct.unpack_from("<8f", raw, NODE_MATRIX)
        cx = struct.unpack_from("<4f", raw, NODE_CXFORM)
        if not all(math.isfinite(v) and abs(v) < 1e7 for v in m + cx):
            return None, parent, handle
        if cx[3] <= 0.01 and not any(struct.unpack_from("<8f", raw, NODE_BOUNDS)):
            cx = (cx[0], cx[1], cx[2], 1.0)
        return ((m[0], m[1], m[3], m[4], m[5], m[7]), cx, flags), parent, handle

    def place(self, docview: int, listener: int | None = None):
        """The owner chain, stage position, tint, hiddenness and rootedness of a DocView's field.

        `listener` is the DocView's, when the caller has read it already."""
        if listener is None:
            listener = self.pm.ptr(docview + DOCVIEW_LISTENER)
        obj = self.pm.ptr(listener + LISTENER_OWNER) if listener else None
        if not obj:
            return None
        nodes = []
        chain = []
        while obj and obj not in chain and len(chain) < MAX_DEPTH:
            node = self._node(obj)
            if node is None:
                break
            nodes.append(node)
            chain.append(obj)
            obj = self._parent(obj)
        if not chain:
            return None
        world = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
        tint = [1.0, 1.0, 1.0, 1.0]
        for matrix, cx, _flags in reversed(nodes):
            world = _compose(world, matrix)
            tint = [t * c for t, c in zip(tint, cx)]
        hidden = any(not flags & NODE_VISIBLE for _m, _cx, flags in nodes[1:])
        rooted = nodes[-1][2] & MOVIE_ROOT_FLAGS == MOVIE_ROOT_FLAGS
        x, y = world[2] / TWIPS_PER_PIXEL, world[5] / TWIPS_PER_PIXEL
        return tuple(chain), x, y, tuple(tint), hidden, rooted

    def chain_states(self, chain: tuple[int, ...]) -> str:
        """Each object's flag word and raw alpha up a chain, "e" where its bounds are empty, for logs."""
        states = []
        for obj in chain:
            entry = self.pm.ptr(obj + DISPLAY_RENDER_NODE)
            data = self.pm.ptr(entry + RENDER_NODE_DATA) if entry else None
            raw = self.pm.read(data, NODE_BOUNDS + 0x20) if data else None
            if not raw:
                states.append("-")
                continue
            flags = struct.unpack_from("<H", raw, NODE_FLAGS)[0]
            alpha = struct.unpack_from("<f", raw, NODE_CXFORM + 12)[0]
            empty = "e" if not any(struct.unpack_from("<8f", raw, NODE_BOUNDS)) else ""
            states.append(f"{flags:x}/{alpha:.2f}{empty}")
        return " ".join(states)

    def children(self, obj: int) -> list[int]:
        """The display objects directly inside `obj`.

        Only those that name `obj` as their parent. A real child always does,
        and garbage left by a screen being torn down almost never will, so a
        walk that strays into freed memory stops there instead of following a
        made-up list of thousands of children.
        """
        count = self.pm.u32(obj + DISPLAY_CHILD_COUNT) or 0
        data = self.pm.ptr(obj + DISPLAY_CHILDREN)
        if not data or not 0 < count <= MAX_CHILDREN:
            return []
        raw = self.pm.read(data, count * DISPLAY_CHILD_STRIDE)
        if not raw or len(raw) < count * DISPLAY_CHILD_STRIDE:
            return []
        entries = (struct.unpack_from("<Q", raw, i * DISPLAY_CHILD_STRIDE)[0] for i in range(count))
        return [
            kid for kid in entries
            if kid > 0x10000 and not kid & 7 and self.pm.ptr(kid + DISPLAY_PARENT) == obj
        ]

    # ------------------------------------------------------------- selection
    def mark_choices(self, items: list[TextItem]) -> None:
        """Find the selected entry in a group that is not marked with gold.

        A group is a container whose children each hold exactly one short
        label. Two ways of marking the selection are recognised: a prompt's
        buttons, where the selected one has extra layers and its label sits
        deeper, and a grid of tiles, where it is drawn brighter than the rest.
        Gold elsewhere on screen does not stop either: a prompt opened from a
        menu sits over that menu's gold entry.

        On character select the fighters' names are the selection instead. See
        `mark_fighters`.
        """
        shown = [it for it in items if it.shown]
        groups: dict[int, dict[int, list]] = defaultdict(lambda: defaultdict(list))
        for it in shown:
            for level in range(1, len(it.chain)):
                groups[it.chain[level]][it.chain[level - 1]].append((it, level - 1))
        for container, slots in groups.items():
            if len(slots) == 1:
                self._mark_lone_button(container, slots, shown)
                continue
            if any(len(held) != 1 for held in slots.values()):
                continue
            if any(len(held[0][0].text.strip()) > CHOICE_TEXT_LIMIT for held in slots.values()):
                continue
            if self._mark_by_layers(container, slots):
                continue
            self._mark_by_brightness(container, slots)
            self._mark_dark_label(container, slots)
        self._mark_highlighted_rows(shown, groups)
        self._mark_single_move(shown, groups)
        self._mark_picture_grids(shown, items)
        mark_fighters(shown)
        mark_results(shown)
        mark_versus(shown)
        mark_trial(shown)
        mark_notice(shown)
        mark_purchased(shown)
        self._mark_ticks(shown)
        if not any(it.selected for it in shown):
            stage = stage_on_offer(shown)
            if stage is not None:
                stage.chosen = True

    def _note_story_clears(self, items: list[TextItem]) -> None:
        """General Story: whether the chapter or scene the cursor is on is cleared, as its number's note."""
        if not in_general_story(items):
            return
        for it in items:
            if not (it.shown and it.selected and it.part == STORY_NUMBER and it.text.strip().isdigit()
                    and len(it.chain) > STORY_ROW_DEPTH):
                continue
            shown_parts = set()
            for part in self.children(it.chain[STORY_ROW_DEPTH]):
                name = self.object_name(part)
                node = self._node(part) if name in STORY_CLEAR_PARTS or name == STORY_LOCK_PART else None
                if node is not None and node[2] & NODE_VISIBLE:
                    shown_parts.add(name)
            it.note = story_clear_words(shown_parts)

    def _note_trial_cleared(self, items: list[TextItem]) -> None:
        """Whether the trial tile the cursor is on is cleared, as its number's note."""
        for it in items:
            if not (it.shown and it.selected and it.part == TRIAL_TILE and len(it.chain) > TRIAL_TILE_DEPTH):
                continue
            icon = next((k for k in self.children(it.chain[TRIAL_TILE_DEPTH])
                         if self.object_name(k) == TRIAL_CLEAR_ICON), None)
            node = self._node(icon) if icon else None
            if node is not None:
                it.note = TRIAL_CLEARED if node[2] & NODE_VISIBLE else TRIAL_NOT_CLEARED

    def _mark_highlighted_rows(self, shown: list[TextItem], groups) -> None:
        """Mark the text on a list row whose highlight bar is on, when the list has no gold.

        Unlike a prompt's buttons, the row is not recorded as a group: a list
        coming into view is not a prompt opening, and should not have the text
        around it read out as though it were a question.
        """
        def appearance(obj):
            node = self._node(obj)
            return None if node is None else (node[1], node[2])

        kids = _remembering(self.children)
        for container, slots in groups.items():
            if len(slots) < SHORT_LIST_ROWS:
                continue
            if any(it.highlighted for held in slots.values() for it, _level in held):
                continue
            row = highlighted_row(kids, appearance, grid_tiles(kids, container, minimum=SHORT_LIST_ROWS),
                                  self.object_name)
            if row is None:
                row = highlighted_mixed_row(kids, appearance, container, self.object_name)
            if row is None:
                continue
            for it in shown:
                if row in it.chain:
                    it.chosen = True
                    it.row = row

    def _mark_single_move(self, shown: list[TextItem], groups) -> None:
        """The only move in a Command List section, which nothing else can mark.

        With two moves or more the row the cursor is on shows one part the
        others hide. With one there is nothing to compare, so on the Command
        List, and only while nothing else there is selected, a list whose text
        all sits in one move row, many parts each a background and a holder,
        is taken as the selection: the one move is the one the cursor is on.
        """
        note = next((it for it in shown if it.text.strip() == COMMAND_LIST_NOTE and it.chain), None)
        if note is None:
            return
        # Only the Command List's own movie: a trial's step layers behind the
        # pause menu are still marked at this point, and cleared later.
        movie = note.chain[-1]
        if any(it.chosen for it in shown if it.chain and it.chain[-1] == movie):
            return
        kids = _remembering(self.children)
        best = None
        for container, slots in groups.items():
            if len(slots) != 1:
                continue
            (row, held), = slots.items()
            if len(held) < 2 or (best is not None and len(held) >= len(best[1])):
                continue
            parts = kids(row)
            if len(parts) < MOVE_ROW_MIN_PARTS or any(len(kids(p)) != MOVE_ROW_PART_CHILDREN for p in parts):
                continue
            if any(len(kids(other)) >= MOVE_ROW_MIN_PARTS for other in kids(container) if other != row):
                continue
            best = (row, held)
        if best is not None:
            for it, _level in best[1]:
                if not it.highlighted:
                    it.chosen = True

    def _mark_ticks(self, shown: list[TextItem]) -> None:
        """Whether each selected checklist entry is ticked. Only the selected
        ones, since that is all that is said and each costs a few reads."""
        def x_of(obj):
            node = self._node(obj)
            return None if node is None else node[0][2]

        kids = _remembering(self.children)
        # Random Stage Settings' Setting menu, opened on a stage with a second
        # version, is a checklist of two: which versions "???" may pick.
        foot = footer(shown)
        alike_needed = 1 if foot is not None and foot.text.strip() == RANDOM_STAGE_LINE else 2
        for it in shown:
            # A stage in Random Stage Settings has its tick from its tile already.
            if it.selected and it.ticked is None:
                it.ticked = tick_state(kids, x_of, it.chain, alike_needed)

    def _mark_picture_grids(self, shown: list[TextItem], items: list[TextItem]) -> None:
        """Name the selected tile of a grid of pictures by the label nearest it.

        The Home screen's flags are named by their country instead, added to
        `items` and `shown` as a selected text of their own.

        The grids come from the last walk of the tree, but their tiles are
        listed afresh on every read. Moving down a row scrolls the stage grid
        and changes its tiles, and a list kept from the walk left the new row's
        stage unnamed for up to two seconds.
        """
        def appearance(obj):
            node = self._node(obj)
            return None if node is None else (node[1], node[2])

        kids = _remembering(self.children)
        for grid in list(self._grids):
            if grid in self._text_grids:
                continue
            if any(grid in it.chain for it in shown):
                # Its tiles carry text, which the other rules read. Remember
                # that: a list scrolling empties its rows for a moment, and a
                # list taken for a grid of pictures then was named after the
                # nearest text, which read out "BGM LIST" with every scroll.
                self._text_grids.add(grid)
                continue
            tiles = self._tiles_of(kids, grid)
            if not tiles:
                continue  # gone since the last walk
            tile = selected_tile(kids, appearance, tiles)
            if tile is None and self.on_home_screen:
                tile = self._flag_under_cursor(kids, tiles)
            if tile is None:
                # Random Stage Settings dims every stage left out, so more
                # than one tile is drawn differently; the outline, a part
                # shown on the cursor's tile alone, still marks it. In every
                # recording this agrees with the rule above wherever that
                # decides, and decides nowhere else.
                tile = highlighted_row(kids, appearance, tiles)
            if tile is None:
                continue
            up = [grid]
            while len(up) < MAX_DEPTH:
                parent = self.pm.ptr(up[-1] + DISPLAY_PARENT)
                if not parent or parent in up:
                    break
                up.append(parent)
            country = self._grid_country(tiles, tile)
            if country is not None:
                # The Home screen's flags carry no text, so the country is
                # said as though its name were written on the tile. The tab
                # above, "All" and the rest switched with LB and RB, counts as
                # selected too, so switching says it before the country, as
                # the user asked; with no tile of its own it is not news on a
                # move within the grid.
                tab = name_for_grid(up, shown)
                if tab is not None:
                    tab.chosen = True
                named = self._tile_text(country_name(country), tile, up)
                if named is not None:
                    # Tied to the tab as well as the tile, so switching tabs
                    # names the flag landed on even when it is the same one.
                    named.slot = hash((tile, tab.text if tab is not None else "")) & 0x7FFFFFFFFFFFFFFF
                    shown.append(named)
                    items.append(named)
                continue
            label = name_for_grid(up, shown)
            if label is not None:
                foot = footer(shown)
                line = foot.text.strip() if foot is not None else ""
                # The tab above a stage grid, switched with LB and RB, two
                # levels further off than the stage's name. Marked too, so
                # switching says it; a move within the grid leaves it as it was.
                # Only the stage grids: near another grid it could be a heading.
                tab = None
                if line.startswith(STAGE_GRID_LINES):
                    tab = name_for_grid(up, [it for it in shown if it is not label], GRID_TAB_REACH)
                    if tab is not None and len(tab.text.strip()) > CHOICE_TEXT_LIMIT:
                        tab = None
                # In Random Stage Settings the name under the grid and the
                # outline on the tiles do not move in the same read, and a
                # stage was said with its neighbour's tick: "The Grid. Not
                # ticked", "Dojo. Ticked" (2026-09-23). There tile, name and tab
                # must agree for two reads running before the stage is named.
                pair = (tile, label.text, tab.text if tab is not None else None)
                last = self._grid_pairs.get(grid)
                self._grid_pairs[grid] = pair
                if line == RANDOM_STAGE_LINE and last != pair:
                    # A tab unchanged stays marked, so it is not said again on
                    # every move; a new one waits to be said with its stage,
                    # which would otherwise cut it off.
                    if tab is not None and last is not None and last[2] == tab.text:
                        tab.chosen = True
                    continue
                label.chosen = True
                label.group = grid
                label.slot = tile
                if tab is not None:
                    tab.chosen = True
                if line == RANDOM_STAGE_LINE:
                    owned, included = random_stage_state(kids, appearance, tile)
                    if not owned:
                        label.note = RANDOM_STAGE_NOT_OWNED
                    else:
                        label.ticked = included

    def _tiles_of(self, kids, obj: int) -> list[int]:
        """A grid's tiles by the usual rule, or on the Home screen its flag tiles however few."""
        tiles = grid_tiles(kids, obj)
        if tiles or not self.on_home_screen:
            return tiles
        inside = kids(obj)
        candidates = [k for k in inside if len(kids(k)) >= 2]
        if not candidates or tile_country(self.pm.ptr, self.pm.read, candidates[0]) is None:
            return []
        return [k for k in candidates if tile_country(self.pm.ptr, self.pm.read, k) is not None]

    def _flag_under_cursor(self, kids, tiles: list[int]) -> int | None:
        """The flag tile with every part shown, its outline among them, when no other is."""
        def shown_parts(tile):
            parts = kids(tile)
            nodes = [self._node(part) for part in parts]
            return sum(1 for node in nodes if node is not None and node[2] & NODE_VISIBLE), len(parts)

        # Only flags: the row of dots marking the tab is a grid on this screen too.
        counts = {tile: shown_parts(tile) for tile in tiles
                  if tile_country(self.pm.ptr, self.pm.read, tile) is not None}
        whole = [tile for tile, (visible, total) in counts.items() if visible == total]
        return whole[0] if len(whole) == 1 else None

    def _grid_country(self, tiles: list[int], tile: int) -> str | None:
        """The selected tile's country, if this grid is the Home screen's flags."""
        code = tile_country(self.pm.ptr, self.pm.read, tile)
        if code is None:
            return None
        others = [t for t in tiles if t != tile][:COUNTRY_CHECK_TILES - 1]
        if any(tile_country(self.pm.ptr, self.pm.read, t) is None for t in others):
            return None
        return code

    def _tile_text(self, text: str, tile: int, up: list[int]) -> TextItem | None:
        """A selected text standing for a tile that has none, placed where the tile is."""
        chain = (tile, *up)
        world = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
        for obj in reversed(chain):
            node = self._node(obj)
            if node is None:
                return None
            world = _compose(world, node[0])
        return TextItem(text, world[2] / TWIPS_PER_PIXEL, world[5] / TWIPS_PER_PIXEL, (1.0, 1.0, 1.0, 1.0),
                        len(chain), 0, chain, chosen=True, group=up[0], slot=tile)

    def _mark_by_layers(self, container: int, slots) -> bool:
        """A prompt's buttons: the selected one has its outline and fill as extra children.

        Not a row of figures. A Fighter Profile's Win Ratio by Character lists
        each fighter beside "WINS: ", "MATCH: " and their numbers, the name a
        layer deeper and with a part more, and every row's name was taken for
        a prompt's chosen answer and the numbers read out as its question
        (2026-09-22). A prompt's other answers are words.
        """
        layers = {slot: self.pm.u32(slot + DISPLAY_CHILD_COUNT) or 0 for slot in slots}
        most = max(layers.values())
        if list(layers.values()).count(most) != 1:
            return False
        winner = next(slot for slot, n in layers.items() if n == most)
        (item, nesting), = slots[winner]
        if not all(nesting > held[0][1] for slot, held in slots.items() if slot != winner):
            return False
        if any(_label_or_figure(held[0][0].text) for slot, held in slots.items() if slot != winner):
            return False
        item.chosen = True
        item.group = container
        return True

    def _mark_lone_button(self, container: int, slots, shown: list[TextItem]) -> None:
        """A notice's only button, such as Close: built as a prompt's chosen button.

        The Trials notice in Challenges ("Some combos or move properties...")
        is the Exit prompt's template with one button: a row holding one
        button of six children, its label inside a layer, and the message
        beside the row in the same panel. With nothing to compare it with,
        the layers rule never looked at it, and the notice was silent. Nothing
        in three recordings was built this way.
        """
        (slot, held), = slots.items()
        if len(held) != 1:
            return
        item, nesting = held[0]
        if nesting != LONE_BUTTON_NESTING or len(item.text.strip()) > CHOICE_TEXT_LIMIT:
            return
        if self.pm.u32(container + DISPLAY_CHILD_COUNT) != 1:
            return
        if self.pm.u32(slot + DISPLAY_CHILD_COUNT) != CHOSEN_BUTTON_CHILDREN:
            return
        at = item.chain.index(container)
        panel = item.chain[at + 1] if at + 1 < len(item.chain) else None
        if panel is None or not any(it is not item and panel in it.chain and container not in it.chain
                                    for it in shown):
            return
        item.chosen = True
        item.group = container

    def _mark_by_brightness(self, container: int, slots) -> None:
        """A grid of tiles: the one you are on is drawn brighter than the rest.

        The Favorite Character grid and the voice language grid dim every
        other name to 0.75 and leave the selected one at full brightness, the
        reverse of a menu's gold. Only for three tiles or more, only when none
        is gold, and only when the brightest is alone, clearly ahead of a group
        that mostly shares one tint, and the same size as most of them, so a
        heading above dim entries is not taken for a selection.
        """
        if len(slots) < BRIGHT_GROUP_MIN:
            return
        labels = [held[0][0] for held in slots.values()]
        if any(it.highlighted for it in labels):
            return
        def brightness(it):
            return sum(it.tint[:3]) * it.tint[3]
        ranked = sorted(labels, key=brightness, reverse=True)
        top, rest = ranked[0], ranked[1:]
        if brightness(rest[0]) > brightness(top) - BRIGHTNESS_MARGIN:
            return
        tints = [tuple(round(c, 2) for c in it.tint) for it in rest]
        if max(tints.count(t) for t in tints) * 2 < len(rest):
            return
        boxes = [tuple(round(v) for v in it.box) for it in rest]
        usual = max(set(boxes), key=boxes.count)
        if boxes.count(usual) * 2 < len(rest) or tuple(round(v) for v in top.box) != usual:
            return
        top.chosen = True
        top.group = container

    def _mark_dark_label(self, container: int, slots) -> None:
        """A list that draws the row the cursor is on in black and the rest in white.

        A Fighter Profile's KO and KO'd ratio pages pair two rows, the fighter
        and "All Characters" or an opponent, and nothing else marks the row
        the cursor is on: no gold, and the parts that differ between the rows
        include the arrows, which hide at the end of a row's choices as well.
        Only the label's colour is certain. In 2,934 recorded screens and
        every log, the testers' too, no black text showed anywhere else.

        Not recorded as a group, as the highlight bar rule is not: this is a
        list, and the text around it is no question to be read out.
        """
        labels = [held[0][0] for held in slots.values()]
        if any(it.highlighted for it in labels):
            return
        def opaque(it):
            return it.tint[3] >= OPAQUE_LABEL
        dark = [it for it in labels if opaque(it) and max(it.tint[:3]) <= DARK_LABEL]
        if len(dark) != 1:
            return
        if not all(opaque(it) and min(it.tint[:3]) >= LIGHT_LABEL for it in labels if it is not dark[0]):
            return
        dark[0].chosen = True

    def _hidden_ancestors(self, chain: tuple[int, ...]) -> list[int]:
        """The objects above a field whose render node has its visible bit clear."""
        hidden = []
        for obj in chain[1:]:
            node = self._node(obj)
            if node is not None and not node[2] & NODE_VISIBLE:
                hidden.append(obj)
        return hidden

    def _show_hidden_stage_select(self, every: list[TextItem]) -> None:
        """Read stage select's panel even while its container is marked hidden.

        Stage select and character select are panels of one movie. Backing out
        of character select, stage select is back on screen but its panel's
        container can keep its visible bit clear until the stage is changed a
        few times, and for up to a minute nothing counted as showing: the log
        grouped "STAGE SELECT" under "parent hidden". Only when nothing at all
        is showing, which is never true while character select really is on
        screen, is text under the same hidden containers as stage select's
        conditions counted as showing.
        """
        conditions = [it for it in every
                      if it.hidden and it.rooted and it.depth >= 2 and stage_condition(it.text)]
        if len({stage_condition(it.text)[0] for it in conditions}) < 2:
            return
        panels = set()
        for it in conditions:
            panels.update(self._hidden_ancestors(it.chain))
        if not panels:
            return
        for it in every:
            # Only text hidden by those containers and nothing else, so character
            # select's leftovers under their own hidden panel stay hidden.
            if it.hidden and panels.intersection(it.chain):
                if set(self._hidden_ancestors(it.chain)) <= panels:
                    it.hidden = False

    def _show_final_opponent(self, every: list[TextItem]) -> None:
        """Read Arcade's final opponent on the result screen offering FINAL STAGE.

        With two opponents to choose from, the cards are an ordinary gold menu.
        Before the final stage there is one, SAGAT with his reward, gold like
        a chosen card, but the card object above his name held alpha zero with
        real bounds for the half minute the screen stayed, which elsewhere
        means faded out. Whether it is drawn is not known; the name is the
        game's own final opponent, which the VS screen then confirmed. Only
        text under a card holding a gold fighter's name, in the movie showing
        FINAL STAGE, and hidden by nothing but alpha, is counted as showing.
        """
        marker = next((it for it in every if it.shown
                       and it.text.strip() in (ARCADE_FINAL_STAGE, ARCADE_NEXT_STAGE)), None)
        if marker is None or not marker.chain:
            return
        movie = marker.chain[-1]
        names = fighter_names()
        final = marker.text.strip() == ARCADE_FINAL_STAGE

        def anchors_a_card(it):
            # The bonus stage's card, offered under NEXT STAGE, was silent on
            # 2026-09-16 for the same reason the final opponent's was: gold,
            # and faded by alpha alone. With two opponents under NEXT STAGE the
            # cards show normally, so only a fighter under FINAL STAGE counts.
            text = it.text.strip()
            return text == ARCADE_BONUS_STAGE or (final and text in names)

        def only_faded(it):
            return (it.depth >= 2 and it.rooted and not it.hidden and it.on_stage
                    and it.tint[3] <= 0.01 and bool(it.chain) and it.chain[-1] == movie)

        cards = set()
        for it in every:
            if anchors_a_card(it) and only_faded(it) and it.highlighted:
                for obj in it.chain[1:]:
                    node = self._node(obj)
                    if node is not None and node[1][3] <= 0.01:
                        cards.add(obj)
                        break
        for it in every:
            if cards.intersection(it.chain) and only_faded(it):
                it.tint = (it.tint[0], it.tint[1], it.tint[2], 1.0)

    def _show_list_cursor(self, every: list[TextItem]) -> None:
        """Read the fighter a fighter list has just scrolled to.

        Survival's and Trials' lists are two columns of fighters, five rows in
        view. Pressing down from the bottom row scrolls a new row in, and the
        cell the cursor lands on keeps a node at alpha zero with real bounds
        for as long as the cursor stays, while its neighbour's comes up within
        half a second. Its name, score and time were in memory, gold, in
        place, and nothing was said: the user heard RYU to KARIN, then silence
        all the way down, however long they waited (2026-09-30). Going up and
        back down said it, the cell being selected again without a scroll.
        Text hidden by nothing but that cell's alpha counts as showing, under
        a cell holding gold text, when the list around it shows: at least
        `SCROLLED_LIST_ROWS` other rows or cells with text showing under the
        cell's parent or the object above that. General Story's list of chapters does the same, its
        scrolled-to row ("18", "Last Mission", gold at alpha zero) unsaid all
        the way down (2026-10-05), so this is no longer kept to fighters'
        names. A list fading out as a whole fades its other rows too.
        """
        def only_faded(it):
            return (it.depth >= 2 and it.rooted and not it.hidden and it.on_stage
                    and it.tint[3] <= 0.01 and bool(it.chain))

        shown = [it for it in every if it.shown and it.chain]
        cells = set()
        for it in every:
            if not (it.highlighted and only_faded(it)):
                continue
            for at, obj in enumerate(it.chain[1:], start=1):
                node = self._node(obj)
                if node is None or node[1][3] > 0.01:
                    continue
                rows = set()
                for o in shown:
                    if obj in o.chain:
                        continue
                    for container in it.chain[at + 1:at + 3]:
                        if container in o.chain:
                            k = o.chain.index(container)
                            if k > 0:
                                rows.add(o.chain[k - 1])
                            break
                if len(rows) >= SCROLLED_LIST_ROWS:
                    cells.add(obj)
                break
        if not cells:
            return
        for it in every:
            if not (cells.intersection(it.chain) and only_faded(it)):
                continue
            alpha = 1.0
            for obj in it.chain:
                if obj not in cells:
                    node = self._node(obj)
                    alpha *= node[1][3] if node is not None else 0.0
            if alpha > 0.01:
                it.tint = (it.tint[0], it.tint[1], it.tint[2], alpha)

    def _slider_level(self, root: int, depth: int = 0) -> tuple[int, int] | None:
        """(level, most) for a slider of cells somewhere under `root`, or None."""
        if depth > SLIDER_DEPTH:
            return None
        placed = []
        for kid in self.children(root):
            node = self._node(kid)
            if node is not None:
                placed.append((kid, node[0][2] / TWIPS_PER_PIXEL, node[0][5] / TWIPS_PER_PIXEL, node[2]))
        if len(placed) > SLIDER_MIN_CELLS:
            step = placed[1][1] - placed[0][1]
            track = 0
            if SLIDER_STEP[0] <= step <= SLIDER_STEP[1]:
                while (track < len(placed) and abs(placed[track][1] - track * step) <= SLIDER_ALIGN
                       and placed[track][2] == placed[0][2]):
                    track += 1
            if track >= SLIDER_MIN_CELLS:
                levels = []
                for kid, _x, _y, flags in placed[track:]:
                    if not flags & NODE_VISIBLE:
                        continue
                    filled = set()
                    for cell in self.children(kid):
                        node = self._node(cell)
                        if node is None:
                            continue
                        x = node[0][2] / TWIPS_PER_PIXEL
                        at = round(x / step)
                        if abs(x - at * step) <= SLIDER_ALIGN and 0 <= at < track:
                            filled.add(at)
                    if filled:
                        levels.append(len(filled))
                if levels:
                    return max(levels), track
        for kid, *_rest in placed:
            found = self._slider_level(kid, depth + 1)
            if found:
                return found
        return None

    def _mark_sliders(self, out: list[TextItem]) -> None:
        """Give a selected row whose value is a slider of cells its level as a note: "8 of 10".

        Only a gold label with nothing else on its row, since a row that says
        its value in words (Sound Settings' volumes, "BGM Volume" and "3")
        needs no help, and only the selected one, since each look is a walk.
        """
        shown = [it for it in out if it.shown]
        for it in shown:
            if not it.highlighted or it.note or len(it.chain) < 3:
                continue
            if any(other is not it and abs(other.y - it.y) <= 8 and other.x > it.x for other in shown):
                continue
            row = it.chain[2]
            now = time.monotonic()
            if now - self._slider_misses.get(row, float("-inf")) < SLIDER_MISS_FOR:
                continue
            level = self._slider_level(row)
            if level is None:
                self._slider_misses[row] = now
            else:
                it.note = f"{level[0]} of {level[1]}"

    def _show_notice_title(self, every: list[TextItem]) -> None:
        """Read the title of a notice list, drawn while its own field holds alpha zero.

        "Current Missions" and "Currently Available Extra Battle (not
        completed)" were plainly on screen in the screenshot, yet each field's
        own node had alpha zero with real bounds, and nothing above it did.
        Only while a notice list shows, and only for a one-line text beside
        its list hidden by nothing but its own alpha.
        """
        found = _notice_list([it for it in every if it.shown])
        if found is None or len(found[0].chain) < 2:
            return
        holder = found[0].chain[1]
        for it in every:
            line = it.text.strip()
            if (it.shown or it.hidden or not it.rooted or it.depth < 2 or not it.on_stage
                    or it.tint[3] > 0.01 or holder not in it.chain or not line or "\n" in line
                    or len(line) > NOTICE_TITLE_MAX or is_placeholder(line)):
                continue
            own = self._node(it.chain[0])
            above = [self._node(obj) for obj in it.chain[1:]]
            if own is None or own[1][3] > 0.01 or any(node is None or node[1][3] <= 0.01 for node in above):
                continue
            it.tint = (it.tint[0], it.tint[1], it.tint[2], 1.0)

    def _show_path_select(self, every: list[TextItem]) -> None:
        """Read Arcade's path select, whose whole movie sits under a zero alpha.

        The paths (STREET FIGHTER I to V, each with its battles and best score,
        the one you are on gold) were read from the screen before memory took
        over, so they are on screen, yet the top node of their movie holds
        alpha zero with bounds. Nothing in its node data tells it from other
        movies, and a menu left loaded behind another screen may be hidden the
        same way, so this is kept to path select: while its description line
        ("Please select a path...") shows, text hidden by nothing but its
        movie's top alpha counts as showing.
        """
        if not any(it.shown and it.text.strip().startswith(PATH_SELECT_PROMPT) for it in every):
            return
        tops = {}
        for it in every:
            if not (it.depth >= 2 and it.rooted and not it.hidden and it.on_stage and it.tint[3] <= 0.01):
                continue
            top = it.chain[-2]
            if top not in tops:
                node = self._node(top)
                tops[top] = node is not None and node[1][3] <= 0.01 and bool(node[2] & MOVIE_ROOT_FLAGS)
            if not tops[top]:
                continue
            alpha = 1.0
            for obj in it.chain:
                if obj != top:
                    node = self._node(obj)
                    alpha *= node[1][3] if node is not None else 0.0
            if alpha > 0.01:
                it.tint = (it.tint[0], it.tint[1], it.tint[2], alpha)

    # ----------------------------------------------------------------- reads
    def items(self, everything: bool = False, quick: bool = False) -> list[TextItem]:
        """Text on screen in reading order. `everything` keeps the leftovers.

        `quick` sweeps only Scaleform's blocks as found by the last
        `refresh_pages`, for polling. A block Scaleform takes after that is
        missed until the next refresh, so a caller polling quickly must run
        `keep_pages_current` alongside.
        """
        self._pass.nodes, self._pass.parents, self._pass.handles = {}, {}, {}
        try:
            return self._items(everything, quick)
        finally:
            self._pass.nodes = self._pass.parents = self._pass.handles = None

    def _items(self, everything: bool, quick: bool) -> list[TextItem]:
        if quick:
            if self._scaleform_pages is None:
                self.refresh_pages()
            self._probe_gaps()
            docviews = self.docviews(self.quick_pages() + self.extra_pages)
        else:
            pages = self.heap_pages()
            docviews = self.docviews(pages + self.extra_pages)
            self._learn_block_sizes(pages, docviews)
        roots_before = set(self._roots)
        every = []
        for dv in docviews:
            # The DocView's text, listener and box size, in one read.
            head = self.pm.read(dv, DOCVIEW_SIZE + 8)
            if head and len(head) == DOCVIEW_SIZE + 8:
                styled, listener = (struct.unpack_from("<Q", head, at)[0]
                                    for at in (DOCVIEW_TEXT, DOCVIEW_LISTENER))
                if not styled:
                    continue
                size = head[DOCVIEW_SIZE:]
            else:
                styled = listener = size = None
            text = self.field_text(dv, styled)
            if text is None:
                continue
            placed = self.place(dv, listener)
            if placed is None:
                every.append(TextItem(text, -1, -1, (0, 0, 0, 0), 0, dv))
                continue
            chain, x, y, tint, hidden, rooted = placed
            raw = size if size is not None else self.pm.read(dv + DOCVIEW_SIZE, 8)
            box = tuple(v / TWIPS_PER_PIXEL for v in struct.unpack("<2f", raw)) if raw else (0.0, 0.0)
            every.append(TextItem(text, x, y, tint, len(chain), dv, chain, hidden=hidden, box=box,
                                  rooted=rooted, buttons=self.hint_buttons.get(dv, ())))
        if not any(it.shown for it in every):
            self._show_hidden_stage_select(every)
        self._show_final_opponent(every)
        self._show_list_cursor(every)
        self._lend_lone_buttons(every)
        self._show_path_select(every)
        self._show_notice_title(every)
        out = every if everything else [it for it in every if it.shown]
        self._roots = {it.chain[-1] for it in out if it.shown and it.chain}
        if not quick and self._roots != roots_before:
            self.refresh_grids()
        self.on_home_screen = any(it.shown and it.text.strip() == HOME_PROMPT for it in out)
        for it in out:
            # The field itself is seldom named; the element holding it is.
            if it.shown:
                it.part = next((n for n in map(self.object_name, it.chain[:PART_DEPTH]) if n), "")
        name_amounts(out)
        self.mark_choices(out)
        mark_message_log(out)
        clear_tournament_ticks(out)
        self._mark_sliders(out)
        self._note_trial_cleared(out)
        self._note_story_clears(out)
        out.sort(key=lambda it: (round(it.y), it.x))
        if quick:
            selected = tuple(it.text for it in out if it.selected)
            if selected != self._last_selected:
                self._last_selected = selected
                self.refresh_soon()
        return out


def attach() -> ScaleformText | None:
    pid = find_pid(EXE, GAME_PATH_HINT, require_path=True)
    if pid is None:
        return None
    try:
        pm = ProcessMemory(pid)
    except OSError:
        return None
    mod = next((m for m in pm.modules() if m.name.lower() == EXE.lower()), None)
    if mod is None:
        pm.close()
        return None
    return ScaleformText(pm, mod.base)
