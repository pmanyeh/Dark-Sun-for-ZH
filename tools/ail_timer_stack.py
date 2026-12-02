"""Give the AIL timer interrupt its own stack in DGROUP (GitHub issue #1).

The Miles AIL timer server in segment 33A5 switches every timer interrupt to
a private stack, SS:SP = 33A5:03B6, growing down over the zero-filled bytes
33A5:01B6..03B5 (0x200 bytes; "Test" at 33A5:01B2 is its overflow marker,
checked before IRET). Every registered timer callback, including the music
driver's, runs on that stack (lcall cs:[si+6] at 33A5:0498).

That span is 2E86:53A6..55A5 in the window patch_dsun_scratch_cache.py
uses, and the localization's resident code now fills 33A5:01B6..0343 (STATE
0x53B6, CJK_HEIGHT_HELPER 0x53D6, NAMES 0x53F6, ITEM_FORMAT_WRAPPER 0x5414,
the CJB1 cache 0x545A..0x5533). Only 0x72 bytes are left at the top, which
is why cjk_scratch_cache.asm saw "bytes at 0x5534 and above" overwritten.
With General MIDI the callbacks happen to fit; with the MT-32 music setting
they go deeper, overwrite the glyph loader and the game hangs (DOSBox-X) or
exits with "Null pointer assignment" (DOSBox) when the arena music starts.
The original English game does not crash: its stack span is still empty.

Instead of moving the localization's code, this moves the AIL stack:

* The end of DGROUP's BSS (0xA4BC) moves up by STACK_BYTES, exactly as a
  relink with a larger BSS would: the two C0 startup immediates (stack size
  check and BSS clear), the RTL's __heapbase/__brklvl (DGROUP:009A/009C) and
  DGROUP's length in the Borland segment table. C0 then zero-fills the new
  span, and the near heap starts after it, so nothing else owns it.
  _heaplen is 0, so C0 gives DGROUP the full 64 KiB with the main stack at
  0xF000..0xFFFF; the near heap keeps 0xA8BC..0xF000.
* The 24 bytes at 33A5:0426 that save SS:SP and switch to CS:03B6 are
  rewritten in place to switch to DGROUP:A8BC instead, with one added MZ
  relocation for the DGROUP segment word. The restore at 33A5:04AA and the
  "Test" check are unchanged (the marker is simply never reached now).

STACK_BYTES = 0x400 is twice AIL's own 0x200 budget. Provisional, no
measurement behind it: callbacks in the localized game may reach the CJK
drawing code, which needs more stack than the original renderer did.
"""

from __future__ import annotations

import struct

try:
    from .patch_dsun_scratch_cache import mz_relocation_file_offsets, rewrite_mz_relocations
except ImportError:
    from patch_dsun_scratch_cache import mz_relocation_file_offsets, rewrite_mz_relocations

MZ_HEADER_BYTES = 0x5400
DGROUP = 0x4356
AIL_SEGMENT = 0x33A5
BSS_END = 0xA4BC
STACK_BYTES = 0x400
NEW_BSS_END = BSS_END + STACK_BYTES
STACK_TOP = NEW_BSS_END


def _file(segment: int, offset: int) -> int:
    return MZ_HEADER_BYTES + segment * 16 + offset


# Every word that holds DGROUP's BSS end (verified: the only five 0xA4BC words
# in the whole file, load image and overlays).
BSS_END_SITES = (
    (_file(0x0000, 0x006E), "81 C7", "C0: add di, _end (stack size check)"),
    (_file(0x0000, 0x00CA), "B9", "C0: mov cx, _end (BSS clear)"),
    (_file(DGROUP, 0x009A), "", "RTL __heapbase"),
    (_file(DGROUP, 0x009C), "", "RTL __brklvl"),
    (_file(0x419F, 0x0008), "56 43", "segment table: DGROUP length"),
)

ISR_SWITCH = _file(AIL_SEGMENT, 0x0426)
ISR_SWITCH_ORIGINAL = bytes.fromhex(
    "2E 8C 16 B6 03"        # mov cs:[03B6], ss
    "2E 89 26 B8 03"        # mov cs:[03B8], sp
    "8C C8"                 # mov ax, cs
    "8E D0"                 # mov ss, ax
    "BC B6 03"              # mov sp, 03B6
    "2E C7 06 1E 01 00 00"  # mov word cs:[011E], 0
)
ISR_SWITCH_PATCHED = (
    bytes.fromhex("2E 8C 16 B6 03 2E 89 26 B8 03")  # save SS:SP as before
    + b"\xB8" + struct.pack("<H", DGROUP)            # mov ax, DGROUP (relocated)
    + bytes.fromhex("8E D0")                          # mov ss, ax
    + b"\xBC" + struct.pack("<H", STACK_TOP)          # mov sp, new BSS end
    + bytes.fromhex("31 C0 2E A3 1E 01")              # xor ax,ax; mov cs:[011E], ax
)
ISR_DGROUP_WORD = ISR_SWITCH + 11


def apply_ail_timer_stack_patch(image: bytes) -> bytes:
    """Move the AIL timer stack out of the localization's resident code."""
    if len(ISR_SWITCH_PATCHED) != len(ISR_SWITCH_ORIGINAL):
        raise AssertionError("AIL stack switch replacement changed length")
    if not BSS_END + STACK_BYTES <= 0xF000:
        raise AssertionError("AIL stack would reach DGROUP's main stack")
    result = bytearray(image)
    for offset, prefix, origin in BSS_END_SITES:
        prefix_bytes = bytes.fromhex(prefix)
        word = offset + len(prefix_bytes)
        expected = prefix_bytes + struct.pack("<H", BSS_END)
        if image[offset : word + 2] != expected:
            raise ValueError(f"BSS end at 0x{offset:X} ({origin}) found modified bytes")
        struct.pack_into("<H", result, word, NEW_BSS_END)
    end = ISR_SWITCH + len(ISR_SWITCH_ORIGINAL)
    if image[ISR_SWITCH:end] != ISR_SWITCH_ORIGINAL:
        raise ValueError("AIL timer stack switch found modified bytes")
    relocations = mz_relocation_file_offsets(image)
    if any(ISR_SWITCH - 1 <= site < end for site in relocations):
        raise ValueError("AIL timer stack switch overlaps an MZ relocation")
    word_sites = {offset + len(bytes.fromhex(prefix)) for offset, prefix, _ in BSS_END_SITES}
    if any(site - 1 <= word <= site + 1 for word in word_sites for site in relocations):
        raise ValueError("a BSS end word overlaps an MZ relocation")
    result[ISR_SWITCH:end] = ISR_SWITCH_PATCHED
    rewrite_mz_relocations(result, set(), {ISR_DGROUP_WORD})
    return bytes(result)
