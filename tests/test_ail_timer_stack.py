"""AIL timer stack move (GitHub issue #1): byte guards plus a 16-bit run of the ISR."""
import struct
import unittest
from pathlib import Path

from tools.ail_timer_stack import (
    AIL_SEGMENT, BSS_END, DGROUP, ISR_DGROUP_WORD, ISR_SWITCH, ISR_SWITCH_ORIGINAL,
    ISR_SWITCH_PATCHED, MZ_HEADER_BYTES, NEW_BSS_END, STACK_TOP, apply_ail_timer_stack_patch,
)
from tools.patch_dsun_scratch_cache import mz_relocation_file_offsets

try:
    from unicorn import Uc, UC_ARCH_X86, UC_MODE_16, UC_HOOK_CODE, UC_HOOK_INSN
    from unicorn.x86_const import (
        UC_X86_INS_OUT, UC_X86_REG_CS, UC_X86_REG_DS, UC_X86_REG_ES, UC_X86_REG_SP,
        UC_X86_REG_SS, UC_X86_REG_EFLAGS,
    )
    HAVE_UNICORN = True
except ImportError:
    HAVE_UNICORN = False

ORIGINAL_EXE = Path("from Steam/games/Dark Sun-ENG/GAME/DARKSUN/DSUN.EXE")


class AilTimerStackGuards(unittest.TestCase):
    def test_switch_rewrite_keeps_length_and_targets_new_bss_end(self):
        self.assertEqual(len(ISR_SWITCH_PATCHED), len(ISR_SWITCH_ORIGINAL))
        self.assertEqual(ISR_SWITCH_PATCHED[10:13], b"\xB8" + struct.pack("<H", DGROUP))
        self.assertEqual(ISR_SWITCH_PATCHED[15:18], b"\xBC" + struct.pack("<H", STACK_TOP))
        self.assertEqual(STACK_TOP, NEW_BSS_END)
        self.assertLessEqual(NEW_BSS_END, 0xF000)  # DGROUP's main stack starts here

    def test_refuses_foreign_input(self):
        with self.assertRaises((ValueError, struct.error)):
            apply_ail_timer_stack_patch(b"MZ" + bytes(0x60000))


@unittest.skipUnless(ORIGINAL_EXE.exists(), "original DSUN.EXE fixture is not present")
class AilTimerStackOnOriginal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original = ORIGINAL_EXE.read_bytes()
        cls.patched = apply_ail_timer_stack_patch(cls.original)

    def test_only_the_bss_end_words_switch_and_one_relocation_change(self):
        original, patched = self.original, self.patched
        self.assertEqual(len(original), len(patched))
        header = struct.unpack_from("<H", original, 8)[0] * 16
        changed = [i for i in range(header, len(original)) if original[i] != patched[i]]
        old_word, new_word = struct.pack("<H", BSS_END), struct.pack("<H", NEW_BSS_END)
        bss_words = [i for i in range(header, len(original) - 1)
                     if original[i:i + 2] == old_word]
        self.assertEqual(len(bss_words), 5)
        for word in bss_words:
            self.assertEqual(patched[word:word + 2], new_word)
        switch = set(range(ISR_SWITCH, ISR_SWITCH + len(ISR_SWITCH_ORIGINAL)))
        self.assertTrue(set(changed) <= switch | {w + 1 for w in bss_words})
        self.assertEqual(
            mz_relocation_file_offsets(patched) - mz_relocation_file_offsets(original),
            {ISR_DGROUP_WORD},
        )
        self.assertTrue(mz_relocation_file_offsets(original) <= mz_relocation_file_offsets(patched))

    def test_patch_is_not_applied_twice(self):
        with self.assertRaises(ValueError):
            apply_ail_timer_stack_patch(self.patched)


@unittest.skipUnless(HAVE_UNICORN and ORIGINAL_EXE.exists(), "requires Unicorn and the original DSUN.EXE")
class AilTimerStackMachine(unittest.TestCase):
    """Run the AIL timer ISR (33A5:040C) with one due callback."""

    LOAD = 0x1000            # load segment of the image
    CALLBACK = (0x0100, 0x9000)
    OLD_STACK = (0x01B6, 0x03B6)

    def run_isr(self, image):
        header = struct.unpack_from("<H", image, 8)[0] * 16
        body = bytearray(image[header:])
        for site in mz_relocation_file_offsets(image):
            linear = site - header
            if linear + 2 <= len(body):
                value = struct.unpack_from("<H", body, linear)[0]
                struct.pack_into("<H", body, linear, (value + self.LOAD) & 0xFFFF)
        cpu = Uc(UC_ARCH_X86, UC_MODE_16)
        cpu.mem_map(0, 0x100000)
        cpu.mem_write(self.LOAD * 16, bytes(body))
        ail = (AIL_SEGMENT + self.LOAD) * 16
        # Timer 0 active (state 2), due: accumulator 0 + elapsed 1 >= period 1.
        cpu.mem_write(ail + 0x04, struct.pack("<H", 0))
        cpu.mem_write(ail + 0x06, struct.pack("<HH", *self.CALLBACK))
        cpu.mem_write(ail + 0x4A, struct.pack("<H", 0x2222))
        cpu.mem_write(ail + 0x6C, struct.pack("<H", 2) + bytes(32))
        cpu.mem_write(ail + 0x8E, bytes(0x44))
        cpu.mem_write(ail + 0xD2, struct.pack("<I", 1) + b"\xFF" * 0x40)
        cpu.mem_write(ail + 0x116, struct.pack("<I", 1))
        # The callback: retf, after which the ISR returns with IRET to F000:0000.
        cpu.mem_write(self.CALLBACK[1] * 16 + self.CALLBACK[0], b"\xCB")
        cpu.mem_write(0xF0000, b"\xF4")
        seen = {}

        def code(uc, address, size, _):
            if address == self.CALLBACK[1] * 16 + self.CALLBACK[0]:
                seen["ss"] = uc.reg_read(UC_X86_REG_SS)
                seen["sp"] = uc.reg_read(UC_X86_REG_SP)
            if address == 0xF0000:
                seen["final_ss"] = uc.reg_read(UC_X86_REG_SS)
                seen["final_sp"] = uc.reg_read(UC_X86_REG_SP)
                uc.emu_stop()

        cpu.hook_add(UC_HOOK_CODE, code)
        cpu.hook_add(UC_HOOK_INSN, lambda uc, port, size, value, _: None, None, 1, 0, UC_X86_INS_OUT)
        ss, sp = 0x7000, 0x0400
        cpu.mem_write(ss * 16 + sp - 6, struct.pack("<HHH", 0x0000, 0xF000, 0x0202))
        for register, value in ((UC_X86_REG_SS, ss), (UC_X86_REG_SP, sp - 6),
                                (UC_X86_REG_CS, AIL_SEGMENT + self.LOAD),
                                (UC_X86_REG_DS, 0x3333), (UC_X86_REG_ES, 0x4444),
                                (UC_X86_REG_EFLAGS, 0x0002)):
            cpu.reg_write(register, value)
        cpu.emu_start(ail + 0x040C, 0x100000, count=5000)
        old_stack = bytes(cpu.mem_read(ail + self.OLD_STACK[0], self.OLD_STACK[1] - self.OLD_STACK[0]))
        return seen, (ss, sp), old_stack

    def test_original_runs_callbacks_on_the_ail_segment_stack(self):
        seen, (ss, sp), old_stack = self.run_isr(ORIGINAL_EXE.read_bytes())
        self.assertEqual(seen["ss"], AIL_SEGMENT + self.LOAD)
        self.assertGreater(seen["sp"], self.OLD_STACK[0])
        self.assertLess(seen["sp"], self.OLD_STACK[1])
        self.assertNotEqual(old_stack, bytes(len(old_stack)))
        self.assertEqual((seen["final_ss"], seen["final_sp"]), (ss, sp))

    def test_patched_runs_callbacks_on_the_new_dgroup_stack(self):
        seen, (ss, sp), old_stack = self.run_isr(apply_ail_timer_stack_patch(ORIGINAL_EXE.read_bytes()))
        self.assertEqual(seen["ss"], DGROUP + self.LOAD)
        self.assertGreaterEqual(seen["sp"], BSS_END)
        self.assertLess(seen["sp"], STACK_TOP)
        # The span the localization's resident code occupies is never written.
        self.assertEqual(old_stack, bytes(len(old_stack)))
        self.assertEqual((seen["final_ss"], seen["final_sp"]), (ss, sp))


if __name__ == "__main__":
    unittest.main()
