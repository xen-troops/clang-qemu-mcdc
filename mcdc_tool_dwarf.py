from __future__ import annotations

from elftools.elf.elffile import ELFFile
from elftools.elf.sections import SymbolTableSection
from elftools.dwarf.descriptions import set_global_machine_arch
from elftools.dwarf.locationlists import (
    LocationExpr,
    LocationParser,
)
from elftools.dwarf.lineprogram import LineProgram, LineState
from elftools.dwarf.die import DIE
from elftools.dwarf.compileunit import CompileUnit
from elftools.dwarf.dwarf_expr import DWARFExprParser, DWARFExprOp
from elftools.dwarf.ranges import RangeEntry, BaseAddressEntry
from mcdc_tool_definitions import (SAST, BoolExpression, BoolVar, NonBoolExpression, NonBoolVar,
                                   FCall, MemberExpr, SizeOf, CCast, IntLiteral, ArraySubscript,
                                   EnumConst, MCDCExprInfo)
import pickle
import argparse
from typing import Optional, Unpack
from pprint import pformat, pprint
from dataclasses import dataclass, fields
from copy import copy
from collections import defaultdict
import capstone
from mcdc_tool_capstone_helper import aarch64_reg_name
from mcdc_tool_s_loc import SFileLoc, SFileLocMap
import os
import logging
import traceback
import functools

log = logging.getLogger(__name__)
log.setLevel(logging.DEBUG)


#Tracing/debugging facilities
def null_trace(prefix: str, msg: str):
    pass


def log_trace(prefix: str, msg: str):
    trace = traceback.extract_stack(limit=2)
    p = f"[{prefix}][{trace[0].name}:{trace[0].lineno}]"
    log.debug(f"{p:32}|{msg}")


TRACE_EXPR_LOCATOR = functools.partial(null_trace, "ExprLocator")
TRACE_CU = functools.partial(null_trace, "HandleCU")
TRACE_MATCH = functools.partial(null_trace, "Match")

# This is a hack to handle cases when we have multiple expressions
# that access the same variable. I am looking at you, print_tainted()
# in common/kernel.c
LAST_SEEN_VAR: Optional[str] = None

class DwarfInlinedFunc:

    def __init__(self, name: str, die: DIE, low_addr: int, high_addr: int):
        self.name = name
        self.die = die
        self.low_addr = low_addr
        self.high_addr = high_addr

    def __repr__(self) -> str:
        return f"<DwarfInlinedFunc {self.name}: {hex(self.low_addr)} - {hex(self.high_addr)}>"


class DwarfLoc:

    def __init__(self, fname: str, lp_state: LineState, seq: int = 0):
        self.fname = fname
        self.lp_state = lp_state
        self.seq = seq
        self.inlines: list[SFileLoc] = []

    def __repr__(self) -> str:
        return f"<DwarfLoc: {self.fname, self.lp_state}>"


def parse_locs(cu, sfilelocs: list[SFileLocMap]) -> list[DwarfLoc]:
    ret: list[LineState] = list()
    seq = 0
    lp: LineProgram = cu.dwarfinfo.line_program_for_CU(cu)
    dirs = [d.decode() for d in lp["include_directory"]]

    def _file_path(entry) -> str:
        path = entry["DW_LNCT_path"].decode()
        directory = dirs[entry["DW_LNCT_directory_index"]]
        if os.path.isabs(path) or os.path.isabs(directory):
            return path
        return os.path.join(directory, path)

    fnames = [_file_path(x) for x in lp["file_names"]]
    lp_entries = lp.get_entries()
    for lp_entry in lp_entries:
        if lp_entry.state:
            state = lp_entry.state
            loc = DwarfLoc(fnames[state.file], state, seq)

            # Augment with inline data
            for sl in sfilelocs:
                if sl.origin.fname == loc.fname and sl.origin.line == state.line and sl.origin.col == state.column:
                    loc.inlines = sl.inlines
                    # Heuristic (or hack, depending on how you see
                    # it):
                    # The same inlined expression can appear
                    # multiple times in the same file.  Here we rely
                    # on the fact that locations from DWARF data are
                    # in the same order as location from assembly file
                    sfilelocs.remove(sl)
                    break

            ret.append(loc)
            if state.end_sequence:
                seq += 1
    return ret


CODE_OUT_OF_SECTION = 0


def get_code_for_range(elffile: ELFFile, start, end):
    for sect in elffile.iter_sections():
        if sect["sh_type"] != "SHT_PROGBITS":
            continue
        sect_start = sect["sh_addr"]
        sect_len = sect["sh_size"]
        if start < sect_start or start > sect_start + sect_len:
            continue
        if end > sect_start + sect_len:
            # HACK: caller adds 16 bytes, remove these here
            end -= 16
        if end > sect_start + sect_len:
            sect_name = elffile._get_section_name(sect.header)
            global CODE_OUT_OF_SECTION
            CODE_OUT_OF_SECTION += 1
            raise Exception(
                f"Section {sect_name} holds beginning of range ({start:x}, {end:x})  but not end")
        return sect.data()[start - sect_start:end - sect_start + 4]


class DWVariable:

    def __init__(self, name: str, loc_expr: DWARFExprOp, frame_base: str):
        self.name = name
        self.loc_expr = loc_expr
        self.frame_base = frame_base

    def __repr__(self) -> str:
        return f"<DWVariable: {self.name} at {self.loc_expr} (with FB {self.frame_base})>"


class ExprTraceInfo:

    def __init__(self, expr: SAST, tp: list[TracePoint]):
        self.expr = expr
        self.trace_points = tp

    def tp_to_str(self, tp):
        return hex(tp.addr) + (f":{tp.reg}" if getattr(tp, "reg", None) else "")

    def format(self):
        ret = f"; {self.expr.loc_range}\n"
        ret += f"{self.expr.uuid} " + ",".join(self.tp_to_str(t) for t in self.trace_points) + "\n"
        return ret

    def __str__(self):
        return f"<ExprTraceInfo for expr at {self.expr.loc_range} with {len(self.trace_points)} trace points>"


def _collect_inlines(cu: CompileUnit) -> list[DwarfInlinedFunc]:

    def _process_dies(die: DIE) -> list[DwarfInlinedFunc]:
        ret = []
        for child in die.iter_children():
            if child.tag == "DW_TAG_inlined_subroutine":
                func_info = child.get_DIE_from_attribute("DW_AT_abstract_origin")
                low_pc = child.attributes["DW_AT_low_pc"].value
                high_pc = child.attributes["DW_AT_high_pc"].value - 4
                if child.attributes["DW_AT_high_pc"].form == "DW_FORM_data4":
                    high_pc += low_pc
                name = ""
                if "DW_AT_name" in func_info.attributes:
                    name = func_info.attributes["DW_AT_name"].value.decode()
                elif "DW_AT_abstract_origin" in func_info.attributes:
                    inline_die = func_info.get_DIE_from_attribute("DW_AT_abstract_origin")
                    name = inline_die.attributes["DW_AT_name"].value.decode()
                else:
                    log.warn(f"Can't find function name for inline: {func_info=} {func_info.attributes=}")
                    continue

                ret.append(DwarfInlinedFunc(name, die, low_pc, high_pc))
            if child.has_children:
                ret.extend(_process_dies(child))
        return ret

    return _process_dies(cu.get_top_DIE())


def _addr_inside_inline(inline: DwarfInlinedFunc, addr) -> bool:
    return addr >= inline.low_addr and addr <= inline.high_addr


def _addr_inside_inlines(inlines: list[DwarfInlinedFunc], addr: int) -> bool:
    return any((_addr_inside_inline(inline, addr) for inline in inlines))


@functools.lru_cache
def _file_line_col_in_expr(expr: SAST, fname: str, line: int, col: int) -> bool:
    if expr.loc.file != fname:
        return False
    # Zero values are special
    if not line or not col:
        return False

    if line < expr.loc_range.begin.line or line > expr.loc_range.end.line:
        return False
    if line == expr.loc_range.begin.line and col < expr.loc_range.begin.col:
        return False
    if line == expr.loc_range.end.line and col > expr.loc_range.end.col:
        return False

    return True


@functools.lru_cache
def _loc_is_in_expr(expr: SAST, loc: DwarfLoc) -> bool:
    fname = loc.fname
    line = loc.lp_state.line
    col = loc.lp_state.column

    return _file_line_col_in_expr(expr, fname, line, col) or any(
        (_file_line_col_in_expr(expr, i.fname, i.line, i.col) for i in loc.inlines))


def _get_inlined_func_by_addr(inlines: list[DwarfInlinedFunc],
                              addr: int) -> Optional[DwarfInlinedFunc]:
    for inline in inlines:
        if _addr_inside_inline(inline, addr):
            return inline

    return None


def _get_locations_for_inline(locations: list[DwarfLoc],
                              inline: DwarfInlinedFunc) -> list[DwarfLoc]:
    start_idx = None
    end_idx = None
    for idx, loc in enumerate(locations):
        addr = loc.lp_state.address
        if _addr_inside_inline(inline, addr):
            end_idx = idx
            if not start_idx:
                start_idx = idx

    assert start_idx
    assert end_idx

    TRACE_EXPR_LOCATOR(
        f"Addr ranges for {inline}: {locations[start_idx].lp_state.address:x} - {locations[end_idx].lp_state.address:x} "
    )
    return locations[start_idx:end_idx + 1]


def _function_name_in_inlines(fname: str, inlines: list[DwarfInlinedFunc]):
    return any((fname == inline.name for inline in inlines))


def _collect_subprograms(cu: CompileUnit) -> dict[str, list[DWARFRange]]:
    """Address ranges of the functions this CU emitted code for, by name."""
    ret: dict[str, list[DWARFRange]] = defaultdict(list)
    for die in cu.iter_DIEs():
        if die.tag != "DW_TAG_subprogram" or "DW_AT_name" not in die.attributes:
            continue
        name = die.attributes["DW_AT_name"].value.decode()
        if "DW_AT_ranges" in die.attributes:
            ret[name].extend(_parse_dw_at_ranges(die.attributes["DW_AT_ranges"], cu))
        elif "DW_AT_low_pc" in die.attributes:
            ret[name].extend(_simple_range_to_ranges(die))
    return ret


def _expr_owns_code_at(expr: SAST, addr: int, inlines: list[DwarfInlinedFunc],
                       subprograms: dict[str, list[DWARFRange]]) -> bool:
    """True if addr belongs to the function the expression was written in."""
    name = expr.function_name()
    if name == "(global scope)" or _function_name_in_inlines(name, inlines):
        # Inlined copies are located from the inline ranges already.
        return True
    return any(r.low_pc <= addr <= r.high_pc for r in subprograms.get(name, ()))


def _get_fcalls_in_expr(expr: SAST) -> list[str]:
    ret = []
    if isinstance(expr, FCall):
        if isinstance(expr.fname, NonBoolVar):
            ret.append(expr.fname.name)
    for child in expr.inner:
        ret.extend(_get_fcalls_in_expr(child))
    return ret

def _loc_has_other_expr(expr: SAST, loc: DwarfLoc,
                          by_line: dict[int, list[SAST]]) -> bool:
    if _loc_is_in_expr(expr, loc):
        return False

    for other in by_line.get(loc.lp_state.line, ()):
        if other is not expr and _loc_is_in_expr(other, loc):
            return True

    return False

def _get_addr_ranges_for_expr(expr: SAST, locations: list[DwarfLoc],
                              inlines: list[DwarfInlinedFunc],
                              expr_by_line: dict[int, list[SAST]]) -> list[(int, int)]:
    ret = []
    # Our life would be much easier if there wasn't forced inlines
    # But taking inlines into account, the same expression can appear
    # multiple times in object file

    # Also. this function will be pretty slow, as it scans whole list
    # of locations. Many optimisatation possibilities here
    start_loc: DwarfLoc = None
    end_loc: DwarfLoc = None
    TRACE_EXPR_LOCATOR(f"Looking for address ranges for expr {expr}, {expr.loc_range=}")
    if _function_name_in_inlines(expr.function_name(), inlines):
        # Hard mode
        TRACE_EXPR_LOCATOR(f"   expression belongs to inlined function {expr.function_name()}")
        for inline in inlines:
            if inline.name == expr.function_name():
                # TODO: Optimise me, please. No need to traverse
                # 'locations' for ech inline
                r = _get_addr_ranges_for_expr(expr, _get_locations_for_inline(locations, inline),
                                              [], expr_by_line)
                # Heuristic: we need to include the whole inlined function
                # even if it is absent in DWARF location data
                if not r:
                    continue
                fcalls = _get_fcalls_in_expr(expr)
                if fcalls:
                    TRACE_EXPR_LOCATOR(f"  Function calls in expr: {fcalls}")
                for fcall in fcalls:
                    for inline2 in inlines:
                        if inline2.name == fcall and inline2.low_addr <= r[0][
                                0] and inline2.high_addr >= r[0][0]:
                            if r[0][0] > inline2.low_addr:
                                TRACE_EXPR_LOCATOR(
                                    f"  moving start of expr from {r[0][0]:#x} to {inline2.low_addr:#x}"
                                )
                                # Replace tuple with a new one
                                r[0] = (inline2.low_addr, r[0][1])
                            if r[0][1] < inline2.high_addr:
                                TRACE_EXPR_LOCATOR(
                                    f"  moving end of expr from {r[0][1]:#x} to {inline2.high_addr:#x}"
                                )
                                # Replace tuple with a new one
                                r[0] = (r[0][0], inline2.high_addr)

                ret.extend(r)
    else:
        # Easy mode

        # Find the sequence of the first row that matches the expression
        # by its own file/line/column. A row that matches only through inline
        # origin data may belong to another copy of the code
        expr_seq = None
        for loc in locations:
            if _file_line_col_in_expr(expr, loc.fname, loc.lp_state.line,
                                      loc.lp_state.column):
                expr_seq = loc.seq
                break

        def _loc_matches(loc: DwarfLoc) -> bool:
            """Locations of this expression, including inlines if no own locations found"""
            if _file_line_col_in_expr(expr, loc.fname, loc.lp_state.line,
                                      loc.lp_state.column):
                return True
            return expr_seq is None and _loc_is_in_expr(expr, loc)

        for idx, loc in enumerate(locations):
            if _loc_matches(loc):
                if expr_seq is not None and loc.seq != expr_seq:
                    continue
                # Always update end_loc
                if idx + 1 < len(locations) and locations[idx + 1].seq == loc.seq:
                    end_loc = locations[idx + 1]
                else:
                    end_loc = locations[idx]
                if not start_loc:
                    start_loc = loc
                    # Try to find begining of the statement
                    if not loc.lp_state.is_stmt:
                        for idx2 in range(idx, -1, -1):
                            if _loc_has_other_expr(expr, locations[idx2],
                                                       expr_by_line):
                                break
                            if locations[idx2].lp_state.is_stmt:
                                start_loc = locations[idx2]
                                break

    if start_loc:
        assert end_loc
        ret.append((start_loc.lp_state.address, end_loc.lp_state.address))

    TRACE_EXPR_LOCATOR("  returning [")
    for r in ret:
        TRACE_EXPR_LOCATOR(f"    {r[0]:#x} - {r[1]:#x}")
    TRACE_EXPR_LOCATOR("  ]")
    return ret


class ExprAddressData:

    def __init__(self, expr: SAST, start_addr: int, end_addr: int):
        self.expr = expr
        self.start_addr = start_addr
        self.end_addr = end_addr

    def __repr__(self) -> str:
        return f"<ExprData {hex(self.start_addr)}-{hex(self.end_addr)} for {self.expr} at {self.expr.loc_range}>"


def _get_next_expr_for_processing(locs: list[DwarfLoc], expressions: list[SAST],
                                  inlines: list[DwarfInlinedFunc],
                                  subprograms: dict[str, list[DWARFRange]]
                                  ) -> Optional[ExprAddressData]:
    expr_by_line: dict[int, list[SAST]] = defaultdict(list)
    for expr in expressions:
        if expr.loc and expr.loc.line:
            expr_by_line[expr.loc.line].append(expr)

    for expr in expressions:
        ranges = _get_addr_ranges_for_expr(expr, locs, inlines, expr_by_line)
        for r in ranges:
            if not _expr_owns_code_at(expr, r[0], inlines, subprograms):
                TRACE_EXPR_LOCATOR(
                    f"  {r[0]:#x} is outside {expr.function_name()}, dropping range")
                continue
            yield ExprAddressData(expr, r[0], r[1] + 24)


FAIL_COUNTER = 0
ELF_RANGE_FAIL_CNT = 0
LEAF_MISMATCH_CNT = 0


def _get_inlines_to_skip(expr: ExprAddressData, inlines: list[DwarfInlinedFunc],
                         used_funcs: list[str]) -> list[DwarfInlinedFunc]:

    ret = []
    for inline in inlines:
        # This function is present in expr
        if inline.name in used_funcs or inline.name == expr.expr.function_name():
            continue
        # Inline actually covers all expr
        if inline.low_addr < expr.start_addr or inline.high_addr > expr.end_addr:
            continue
        # This may be parent inline function of current functions
        if inline.low_addr <= expr.start_addr < inline.high_addr:
            continue

        # XXX: Make sure that we'll keep end of inlined function
        c = copy(inline)
        c.high_addr -= 4
        ret.append(c)
    return ret

faillog = open("dwarf_parser_failures.log", "wt")

# The line DWARF gives to code that belongs to no source line of its own
COMPILER_GENERATED = 0

# How far past the read back the branch consuming it is allowed to sit
MERGE_BLOCK_LEN = 8


def _stack_slot(instr: capstone.CsInsn) -> Optional[tuple[int, int]]:
    """The (base register, offset) a load or a store addresses, if it has one"""
    if not instr.operands:
        return None

    operand = instr.operands[-1]
    if operand.type != capstone.arm64_const.ARM64_OP_MEM:
        return None

    return (operand.value.mem.base, operand.value.mem.disp)


def _is_move_or_mask(instr: capstone.CsInsn) -> bool:
    """
    True for a move, a jump between blocks, and a mask against an immediate.
    """
    if instr.mnemonic in ("mov", "b"):
        return True

    if instr.mnemonic.startswith(("str", "stur", "ldr", "ldur")):
        return True

    if instr.mnemonic in ("and", "ands"):
        return instr.operands[-1].type == capstone.arm64_const.ARM64_OP_IMM

    return False


def _merge_block_end(instructions: list[capstone.CsInsn], start: int) -> Optional[int]:
    for idx in range(start + 1, min(start + MERGE_BLOCK_LEN, len(instructions))):
        instr = instructions[idx]

        if instr.mnemonic in ("cbz", "cbnz", "tbz", "tbnz"):
            tail = idx + 1
            if tail < len(instructions) and instructions[tail].mnemonic == "b" and \
               instructions[tail].operands[0].imm == instructions[tail].address + 4:
                return tail
            return idx

        if not _is_move_or_mask(instr):
            return None

    return None


def _drop_merge_blocks(instructions: list[capstone.CsInsn], generated: set[int],
                       inline_bounds: set[int]) -> list[capstone.CsInsn]:
    written: set[tuple[int, int]] = set()
    drop: set[int] = set()

    for idx, instr in enumerate(instructions):
        slot = _stack_slot(instr)
        if not slot:
            continue

        if instr.mnemonic.startswith(("str", "stur")):
            written.add(slot)
            continue

        if not instr.mnemonic.startswith(("ldr", "ldur")):
            continue

        if slot not in written or instr.address not in generated:
            continue

        end = _merge_block_end(instructions, idx)
        if end is None:
            continue

        block = range(idx, end + 1)

        if any(instructions[i].address in inline_bounds for i in block):
            TRACE_CU(f"Keeping merge block {instructions[idx].address:x}"
                     f"-{instructions[end].address:x}, it holds an inline boundary")
            continue

        TRACE_CU(f"Dropping merge block {instructions[idx].address:x}"
                 f"-{instructions[end].address:x}")
        drop.update(block)

    if not drop:
        return instructions

    return [insn for idx, insn in enumerate(instructions) if idx not in drop]


def process_cu(cu: CompileUnit, elffile: ELFFile, dis, expressions: list[SAST],
               s_file_locs: list[SFileLocMap]) -> list[TracePoint]:
    global LAST_SEEN_VAR
    LAST_SEEN_VAR = None
    cu_name: str = cu.get_top_DIE().attributes['DW_AT_name'].value.decode()
    TRACE_CU(f"Handling compile unit {cu_name}")
    dwarf_locs = parse_locs(cu, s_file_locs)
    generated = {
        loc.lp_state.address for loc in dwarf_locs
        if loc.lp_state.line == COMPILER_GENERATED
    }
    ret: list[TracePoint] = []
    inlines = _collect_inlines(cu)
    inline_bounds = {
        addr for inline in inlines for addr in (inline.low_addr, inline.high_addr)
    }
    TRACE_CU("Inlines:")
    TRACE_CU(pformat(inlines))
    for next_expr in _get_next_expr_for_processing(dwarf_locs, expressions, inlines,
                                                  _collect_subprograms(cu)):
        # Hack include end of inlined function if its start is in range
        if _addr_inside_inlines(inlines, next_expr.end_addr):
            for inline in inlines:
                if _addr_inside_inline(
                        inline, next_expr.end_addr) and inline.high_addr >= next_expr.end_addr:
                    next_expr.end_addr = inline.high_addr + 16
                    TRACE_CU(f"Extending end of expr to {next_expr.end_addr:x}")
        data = None
        try:
            data = get_code_for_range(elffile, next_expr.start_addr, next_expr.end_addr)
        except Exception:
            pass
        TRACE_CU(f"Found next expr: {next_expr}")
        if not data:
            global ELF_RANGE_FAIL_CNT
            ELF_RANGE_FAIL_CNT += 1
            continue


#            raise Exception(f"Can't get data for expr {next_expr}")
        try:
            instructions = list(dis.disasm(data, next_expr.start_addr))
            # Skip inlined functions if we are not interested in these
            fcalls = _get_fcalls_in_expr(next_expr.expr)
            skip_inlines = _get_inlines_to_skip(next_expr, inlines, fcalls)
            TRACE_CU(f"{skip_inlines=}")
            instructions = [
                insn for insn in instructions if not _addr_inside_inlines(skip_inlines, insn.address)
            ]
            instructions = _drop_merge_blocks(instructions, generated, inline_bounds)
            ret.append(match_bool_expr(cu, elffile, dis, next_expr.expr, instructions, inlines))
        except TypeError:
            raise
        except Exception as e:
            log.warning(f"Got exception {e}. Skipping that expr.")
            TRACE_CU(traceback.format_exc())
            if FAIL_FAST:
                raise e
            global FAIL_COUNTER
            FAIL_COUNTER += 1
    return ret


def process_elf(fname: str,
                mcdc_map: dict[str, MCDCExprInfo],
                target_cu: Optional[str] = None) -> list[ExprTraceInfo]:
    f = open(fname, "rb")
    elffile = ELFFile(f)
    if not elffile.has_dwarf_info():
        raise Exception("We need elf file with debugging information!")
    dwarfinfo = elffile.get_dwarf_info()
    set_global_machine_arch(elffile.get_machine_arch())
    dis = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM)
    dis.detail = True
    ret: list[ExprTraceInfo] = []

    for cu in dwarfinfo.iter_CUs():
        cu_name = cu.get_top_DIE().attributes['DW_AT_name'].value.decode()
        if os.path.basename(cu_name) in ("unwind-dw2.c", "unwind-dw2-fde-dip.c",
                                         "__aarch64_have_sme.c", "unwind-c.c", "lse-init.c",
                                         "lse.S", "__arm_za_disable.S", "__arm_tpidr2_save.S",
                                         "unordtf2.c", "sfp-exceptions.c", "letf2.c"):
            # Nothing good in libgcc internals
            continue

        if cu_name.endswith(".S"):
            log.warning(f"Skipping assembly file {cu_name}")
            continue

        if target_cu and cu_name != target_cu:
            continue
        mcdcinfo = mcdc_map[cu_name]
        ret.extend(process_cu(cu, elffile, dis, mcdcinfo.expressions, mcdcinfo.inline_info))

    return ret

@functools.lru_cache
def _get_variable_loc(die: DIE, addr: int):
    # TODO: Cache this, maybe?
    location_lists = die.dwarfinfo.location_lists()
    loc_parser = LocationParser(location_lists)
    expr_parser = DWARFExprParser(die.dwarfinfo.structs)
    parsed_loc = loc_parser.parse_from_attribute(die.attributes["DW_AT_location"],
                                                 die.cu["version"], die)
    if isinstance(parsed_loc, LocationExpr):
        loc_expr = parsed_loc.loc_expr
    else:
        loc_expr = parsed_loc[0].loc_expr
        # TODO: Need to proces the whole list
        for entity in parsed_loc:
            print(entity, type(entity))
        raise NotImplementedError("Can't handle location expression list")
    return expr_parser.parse_expr(loc_expr)[0]


def _parse_frame_base(attr, func_die: DIE) -> str:
    # TODO: Cache this, maybe?
    location_lists = func_die.dwarfinfo.location_lists()
    loc_parser = LocationParser(location_lists)
    expr_parser = DWARFExprParser(func_die.dwarfinfo.structs)
    parsed_loc = loc_parser.parse_from_attribute(attr, func_die.cu["version"], func_die)
    if isinstance(parsed_loc, LocationExpr):
        loc_expr = parsed_loc.loc_expr
    else:
        raise Exception("Didn't expected frame pointer to be complex expr")
    return expr_parser.parse_expr(loc_expr)[0]


@dataclass
class VariableInfo:
    name: str
    op_type: str
    arg: int
    frame_base: str


@functools.lru_cache
def _func_declares_name(cu: CompileUnit, addr: int, name: str) -> bool:
    """Check whether the function covering 'addr' declares 'name' itself."""

    target_func = False
    for die in cu.iter_DIEs():
        if die.tag == "DW_TAG_subprogram":
            target_func = "DW_AT_low_pc" in die.attributes and \
                     "DW_AT_high_pc" in die.attributes and \
                     any(r.low_pc <= addr <= r.high_pc
                         for r in _simple_range_to_ranges(die))
        elif target_func and die.tag in ("DW_TAG_variable", "DW_TAG_formal_parameter"):
            attr = die.attributes.get("DW_AT_name")
            if attr and attr.value == name:
                return True
    return False


def _is_const_global(cu: CompileUnit, name: str) -> bool:
    """True if 'name' is a const global, which compiler can constant fold"""
    for die in cu.get_top_DIE().iter_children():
        if die.tag != "DW_TAG_variable" or "DW_AT_type" not in die.attributes:
            continue
        attr = die.attributes.get("DW_AT_name")
        if attr and attr.value.decode() == name:
            return die.get_DIE_from_attribute("DW_AT_type").tag == "DW_TAG_const_type"
    return False


def get_variable_at_loc(cu: CompileUnit, addr: int, name: str) -> VariableInfo:
    best_match = None
    for die in cu.get_top_DIE().iter_children():
        # At top level we can have two cases
        # 1. We can have global variable
        if die.tag == "DW_TAG_variable":
            # Anonymous variable (aka const string int most cases)
            if not "DW_AT_name" in die.attributes:
                continue
            if die.attributes["DW_AT_name"].value.decode() == name:
                best_match = DWVariable(name, _get_variable_loc(die, addr), "")
        # 2. We can have function parameter or local variable inside our function
        if die.tag == "DW_TAG_subprogram":
            loc = get_variable_in_func(die, addr, name)
            if loc:
                return VariableInfo(name, loc.loc_expr.op_name, loc.loc_expr.args[0],
                                    loc.frame_base)
            continue

    if best_match:
        return VariableInfo(name, best_match.loc_expr.op_name, best_match.loc_expr.args[0],
                            best_match.frame_base)
    return None


def get_global_variable(elf: ELFFile, name: str) -> VariableInfo:
    sym = find_symbol(elf, name)
    if not sym:
        return None
    return VariableInfo(name, "DW_OP_abs_addr", sym, None)


@functools.lru_cache
def find_symbol(elf: ELFFile, name: str) -> Optional[int]:
    sym_table: SymbolTableSection = elf.get_section_by_name(".symtab")
    if not sym_table:
        raise Exception("Can't find .symtab section in provided ELF")
    assert isinstance(sym_table, SymbolTableSection)
    syms = sym_table.get_symbol_by_name(name)
    if not syms:
        return None
    if len(syms) > 1:
        raise Exception(f"Found more that one symtab entry for {name}")
    return syms[0]["st_value"]


def find_function(cu: CompileUnit, name: str) -> Optional[int]:
    for child in cu.iter_DIEs():
        if child.tag == "DW_TAG_subprogram":
            if child.attributes["DW_AT_name"].value.decode() == name:
                return child.attributes["DW_AT_low_pc"].value
    return None


def is_inlined_function(cu: CompileUnit, name: str) -> bool:
    for child in cu.iter_DIEs():
        if child.tag == "DW_TAG_subprogram":
            if child.attributes["DW_AT_name"].value.decode(
            ) == name and "DW_AT_inline" in child.attributes:
                return True
    return False


def get_enum_value(cu: CompileUnit, name: str) -> Optional[int]:
    for child in cu.iter_DIEs():
        if child.tag == "DW_TAG_enumeration_type":
            for val in child.iter_children():
                if val.tag == "DW_TAG_enumerator" and val.attributes["DW_AT_name"].value.decode(
                ) == name:
                    return val.attributes["DW_AT_const_value"].value
    return None

@dataclass(repr=False)
class DWARFRange:
    low_pc: int
    high_pc: int
    def __repr__(self) -> str:
        return f"<DWARFRange {self.low_pc:x} - {self.high_pc:x}>"

def _parse_dw_at_ranges(attr, cu: CompileUnit) -> list[DWARFRange]:
    range_lists = cu.dwarfinfo.range_lists()
    rl = range_lists.get_range_list_at_offset(attr.value, cu)
    ret = []
    cu_low_pc = cu.get_top_DIE().attributes.get("DW_AT_low_pc")
    base_addr: int = cu_low_pc.value if cu_low_pc else 0
    for entry in rl:
        match(entry):
            case BaseAddressEntry():
                base_addr = entry.base_address
            case RangeEntry():
                if entry.is_absolute:
                    raise NotImplementedError("Can't handle absolute RangeEntry")
                ret.append(DWARFRange(base_addr + entry.begin_offset, base_addr + entry.end_offset))
    return ret

def _simple_range_to_ranges(die: DIE) -> list[DWARFRange]:
    low_pc = die.attributes["DW_AT_low_pc"].value
    high_pc = die.attributes["DW_AT_high_pc"].value - 4
    if die.attributes["DW_AT_high_pc"].form == "DW_FORM_data4":
        high_pc += low_pc

    return [DWARFRange(low_pc, high_pc)]

def get_variable_in_func(func_die: DIE, addr: int, name: str, frame_base: Optional[str] = None):
    # Ugh, inlined function
    if "DW_AT_inline" in func_die.attributes:
        return None

    if "DW_AT_ranges" in func_die.attributes:
        # TODO
        ranges = _parse_dw_at_ranges(func_die.attributes["DW_AT_ranges"], func_die.cu)
    else:
        ranges = _simple_range_to_ranges(func_die)

    for range in ranges:
        if addr >= range.low_pc and addr <= range.high_pc:
            break
    else:
        return None

    best_match = None
    if not frame_base:
        frame_base = _parse_frame_base(func_die.attributes["DW_AT_frame_base"], func_die).op_name
    for child in func_die.iter_children():
        if child.tag in ("DW_TAG_formal_parameter", "DW_TAG_variable"):
            if "DW_AT_name" in child.attributes:
                if child.attributes["DW_AT_name"].value.decode() != name:
                    continue
            elif "DW_AT_abstract_origin" in child.attributes:
                var_info = child.get_DIE_from_attribute("DW_AT_abstract_origin")
                if var_info.attributes["DW_AT_name"].value.decode() != name:
                    continue
            else:
                raise NotImplementedError(f"Dunno what to do with this var: {child}")
            parsed_loc = _get_variable_loc(child, addr)
            best_match = DWVariable(name, parsed_loc, frame_base)
        if child.tag in ("DW_TAG_inlined_subroutine", "DW_TAG_lexical_block"):
            ret = get_variable_in_func(child, addr, name, frame_base)
            if ret:
                return ret

    return best_match


SIZEOF_NONE_CNT = 0


def get_sizeof(cu: CompileUnit, name: str) -> Optional[int]:
    # Just pray that we don't have multidimensional arrays here
    if name == None:
        global SIZEOF_NONE_CNT
        SIZEOF_NONE_CNT += 1
        return None
    array_size = 1
    if "[" in name:
        if name[-1] != "]":
            raise Exception(f"Strange array definition: {name}")
        bracket_pos = name.index("[")
        array_size = int(name[bracket_pos + 1:-1])
        name = name[:bracket_pos]
    for child in cu.iter_DIEs():
        match child.tag:
            case "DW_TAG_base_type":
                if child.attributes["DW_AT_name"].value.decode() == name:
                    return child.attributes["DW_AT_byte_size"].value * array_size
            case "DW_TAG_typedef":
                if child.attributes["DW_AT_name"].value.decode() == name:
                    die = child
                    while die.tag == "DW_TAG_typedef":
                        die = die.get_DIE_from_attribute("DW_AT_type")
                    TRACE_MATCH(die)
                    if "DW_AT_byte_size" in die.attributes:
                        return die.attributes["DW_AT_byte_size"].value
    return None


class MatchError(Exception):

    def __init__(self, msg):
        return super().__init__(msg)


def match_instr_reg_operand(instr: capstone.CsInsn, idx: int, reg: str):
    if idx >= len(instr.operands):
        raise MatchError(
            f"Tried to match {idx}'th operand, but op has only {len(instr.operands)} operands")
    if instr.operands[idx].type != capstone.arm64_const.ARM64_OP_REG:
        raise MatchError(f"{idx}'th operand is not a register: {instr.operands[idx].type}")

    # TODO: Enable this back
    # if not reg_cmp(aarch64_reg_name(instr.operands[idx].reg), reg):
    #     raise MatchError(
    #         f"{idx}'th register is not one that we expect: {aarch64_reg_name(instr.operands[idx].reg)} != {reg}"
    #     )


def get_instr_reg_operand(instr: capstone.CsInsn, idx: int) -> str:
    if idx >= len(instr.operands):
        raise MatchError(
            f"Tried to match {idx}'th operand, but op has only {len(instr.operands)} operands")
    if instr.operands[idx].type != capstone.arm64_const.ARM64_OP_REG:
        raise MatchError(f"{idx}'th operand is not a register: {instr.operands[idx].type}")
    return aarch64_reg_name(instr.operands[idx].reg)

def get_instr_operand_offset(instr: capstone.CsInsn, idx: int) -> int:
    if idx >= len(instr.operands):
        raise MatchError(
            f"Tried to match {idx}'th operand, but op has only {len(instr.operands)} operands")
    if instr.operands[idx].type != capstone.arm64_const.ARM64_OP_MEM:
        raise MatchError(f"{idx}'th operand is not a memory: {instr.operands[idx].type}")
    return instr.operands[idx].value.mem.disp

def get_instr_operand_base_reg(instr: capstone.CsInsn, idx: int) -> int:
    if idx >= len(instr.operands):
        raise MatchError(
            f"Tried to match {idx}'th operand, but op has only {len(instr.operands)} operands")
    if instr.operands[idx].type != capstone.arm64_const.ARM64_OP_MEM:
        raise MatchError(f"{idx}'th operand is not a memory: {instr.operands[idx].type}")
    return instr.operands[idx].value.mem.base


def get_adrp_addr(instr: capstone.CsInsn) -> int:
    if instr.mnemonic != "adrp":
        raise MatchError(f"Tried to get adrp offset for '{instr.mnemonic}' instruction")
    return instr.operands[1].value.imm


def match_instr_get_operand(instr: capstone.CsInsn, idx: int, name: str):
    actual_reg = get_instr_reg_operand(instr, idx)
    if actual_reg != name:
        raise MatchError(
            f"Expected reg {name} at position {idx} but found {actual_reg} for instruction {instr.mnemonic}"
        )


def match_instr_const_operand(instr: capstone.CsInsn, idx: int, value: int):
    if idx >= len(instr.operands):
        raise MatchError(
            f"Tried to match {idx}'th operand, but op has only {len(instr.operands)} operands")
    if instr.operands[idx].type != capstone.arm64_const.ARM64_OP_IMM:
        raise MatchError(f"{idx}'th operand is not an immediate: {instr.operands[idx].type}")
    if instr.operands[idx].value.imm != value:
        raise MatchError(
            f"{idx}'th immediate is not one that we expect: {instr.operands[idx].value.imm} != {value}"
        )


def match_instr_mem_operand(instr: capstone.CsInsn, idx: int, base_reg: str, offset: str):
    if idx >= len(instr.operands):
        raise MatchError(
            f"Tried to match {idx}'th operand, but op has only {len(instr.operands)} operands")
    operand = instr.operands[idx]
    if operand.type != capstone.arm64_const.ARM64_OP_MEM:
        raise MatchError(f"{idx}'th operand is not an memory op: {operand.type}")

    if aarch64_reg_name(operand.value.mem.base) != base_reg:
        raise MatchError(
            f"{idx}'th reg does not match: {aarch64_reg_name(operand.value.mem.base)} != {base_reg}"
        )

    if offset and operand.value.mem.disp != offset:
        raise MatchError(
            f"Offset for memory op does not match: {operand.value.mem.disp} != {offset}")


def match_instr_read_mem_operand(instr: capstone.CsInsn, idx: int, base_reg: str, offset: str):
    if not instr.mnemonic.startswith("ld"):
        raise MatchError(f"Expected ld[us] found {instr.mnemonic}")

    if idx >= len(instr.operands):
        raise MatchError(
            f"Tried to match {idx}'th operand, but op has only {len(instr.operands)} operands")
    operand = instr.operands[idx]
    if operand.type != capstone.arm64_const.ARM64_OP_MEM:
        raise MatchError(f"{idx}'th operand is not an memory op: {operand.type}")

    # TODO: Fix this
    # And for now - just hope for the best...
    # if aarch64_reg_name(operand.value.mem.base) != base_reg:
    #     raise MatchError(
    #         f"{idx}'th reg does not match: {aarch64_reg_name(operand.value.mem.base)} != {base_reg}"
    #     )

    # TODO: Fix this
    # And for now - just hope for the best...
    # if offset and operand.value.mem.disp != offset:
    #     raise MatchError(
    #         f"Offset for memory op does not match: {operand.value.mem.disp} != {offset}")


def match_branch_isntr(instr: capstone.CsInsn, mnemonic: str):
    if instr.mnemonic != mnemonic:
        raise MatchError(f"Expected {mnemonic} found {instr.mnemonic}")


def match_tail_branch(instructions: list[capstone.CsInsn], idx: int):
    if idx + 1 >= len(instructions):
        return

    match_branch_isntr(instructions[idx + 1], "b")


def match_sub_instr(instr: capstone.CsInsn, target_reg, const):
    if instr.mnemonic not in ("subs", "adds"):
        raise MatchError(
            f"Expected opcode 'subs'/'adds' found {instr.mnemonic} at {instr.address:x} (match_sub_instr)"
        )


#    match_instr_reg_operand(instr, 0, target_reg)
#    match_instr_reg_operand(instr, 1, target_reg)
    match_instr_const_operand(instr, 2, const)


def match_sub_instr_regs(instr: capstone.CsInsn, reg1, reg2):
    if instr.mnemonic not in ("subs", "adds"):
        raise MatchError(
            f"Expected opcode 'subs' found {instr.mnemonic} at {instr.address:x} (match_sub_instr_regs)"
        )

    match_instr_reg_operand(instr, 1, reg1)


class TracePoint:

    def __init__(self, addr: int, inverted: bool, bool_expr: BoolExpression,
                 reg: Optional[str] = None):
        self.addr = addr
        self.inverted = inverted
        self.bool_expr = bool_expr
        self.reg = reg

    def __repr__(self) -> str:
        reg = f":{self.reg}" if self.reg else ""
        return f"<TracePoint( 0x{self.addr:06x}{reg} : {self.bool_expr} (inverted: {self.inverted}) )>"


@dataclass
class MatchState:
    instr_idx: int
    target_reg: Optional[str] = None
    partial: bool = False
    last_seen_var: Optional[str] = None
    int_const: Optional[int] = None
    landed_on_branch: bool = False
    saw_per_cpu: bool = False
    implicit_cast_one_more_try: bool = False
    adds: bool = False

    def derive(self, **kwargs: Unpack[MatchState]):
        ret = copy(self)
        for field in fields(self):
            if field.name in kwargs:
                ret.__dict__[field.name] = kwargs[field.name]
                del kwargs[field.name]

        if kwargs:
            raise Exception(f"Unknown values left in kwargs: {kwargs}")

        return ret

    def advance(self, cnt=1):
        return self.derive(instr_idx=self.instr_idx + cnt)


BRANCH_SELECT_INSTR = ("tbz", "tbnz", "cbz", "cbnz", "b.eq", "b.ne",
                       "cset", "csel", "csinc", "cinc", "csetm", "csinv")


def reg_cmp(r1: str, r2: str):
    if r1 is None or r2 is None:
        return False
    if r1.startswith("x") or r1.startswith("w"):
        r1 = r1[1:]
    if r2.startswith("x") or r2.startswith("w"):
        r2 = r2[1:]
    return r1 == r2


def int_const_value(operand: SAST) -> Optional[int]:
    """Value of an integer literal, with an optional unary minus"""
    if isinstance(operand, IntLiteral):
        return operand.value
    if isinstance(operand, NonBoolExpression) and operand.opcode == "-" and \
            len(operand.operands) == 1 and isinstance(operand.operands[0], IntLiteral):
        return -operand.operands[0].value
    return None


def match_bool_expr(cu: CompileUnit, elf: ELFFile, dis, expr: BoolExpression,
                    instructions: list[capstone.CsInsn], inlines: list[DwarfInlinedFunc]):

    FUZZ_MATCHER_FAILURES = 0

    def fuzzy_matcher(func):

        def result(arg1, state: MatchState):
            if not state.partial:
                return func(arg1, state)
            offset = state.instr_idx
            while offset < min(offset + 10, len(instructions)):
                nonlocal FUZZ_MATCHER_FAILURES
                FUZZ_MATCHER_FAILURES += 1
                if FUZZ_MATCHER_FAILURES >= 1000:
                    raise Exception("Fuzzy matcher failed 1000 times. Bailing out")
                try:
                    return func(arg1, state.derive(instr_idx=offset, target_reg=state.target_reg))
                except MatchError as e:
                    TRACE_MATCH(f"   Got exception: {e} instruction offset = {offset} from {func}")
                    offset += 1
            raise MatchError(f"Fuzzy matching failed for {state}")

        return result

    def match_optional_store(state: MatchState) -> MatchState:
        if state.instr_idx >= len(instructions) - 1:
            return state
        if instructions[state.instr_idx].mnemonic in ("mov", "movz") \
        and instructions[state.instr_idx + 1].mnemonic in ("str", "stur"):
            state.instr_idx += 2
        return state

    def match_optional_bool_cast(state: MatchState) -> MatchState:
        instr = instructions[state.instr_idx]
        if instr.mnemonic in ("and", "bic") and reg_cmp(get_instr_reg_operand(instr, 1),
                                                        state.target_reg):
            state.instr_idx += 1
            state.target_reg = get_instr_reg_operand(instr, 0)
        return state

    def bool_is_already_in_reg(state: MatchState, base_reg: str, offset: int) -> bool:
        """The expression starts at a 'bic' and never loads its variable"""
        if state.instr_idx != 0 or instructions[0].mnemonic != "bic":
            return False
        for instr in instructions:
            if not instr.mnemonic.startswith("ld") or len(instr.operands) < 2:
                continue
            operand = instr.operands[1]
            if operand.type != capstone.arm64_const.ARM64_OP_MEM:
                continue
            if aarch64_reg_name(operand.value.mem.base) == base_reg and \
               operand.value.mem.disp == offset:
                return False
        return True

    def match_optional_nop(state: MatchState) -> MatchState:
        instr = instructions[state.instr_idx]
        if instr.mnemonic == "nop":
            state.instr_idx += 1
        return state

    def match_optional_zero_mov(state: MatchState) -> MatchState:
        #TODO: check that it is mov reg, wzr
        instr = instructions[state.instr_idx]
        if instr.mnemonic in ("mov", "movz"):
            state.instr_idx += 1
        return state

    def match_optional_mov(state: MatchState) -> MatchState:
        instr = instructions[state.instr_idx]
        if instr.mnemonic in ("mov", "movz"):
            state.instr_idx += 1
        return state

    END_OF_BLOCK_INSTR = {
        "b", "b.lt", "b.le", "b.ls", "b.lo", "b.gt", "b.ge", "b.hs", "b.hi", "tbnz", "cbnz", "tbz",
        "cbz", "cset", "csel", "ret"
    }

    def ff_to_instruction(state: MatchState, instr: list[str], dont_stop_at: set[str]=set()) -> MatchState:
        skip = state.instr_idx
        while skip < len(instructions):
            if instructions[skip].mnemonic in instr:
                return state.derive(instr_idx=skip)
            # Newer go past end of block
            if instructions[skip].mnemonic in END_OF_BLOCK_INSTR - dont_stop_at:
                break
            skip += 1
        return state

    def is_nop_branch(idx: int) -> bool:
        """check that this insn is 'b pc+4', which marks end of basic block
        """
        instr = instructions[idx]
        if instr.mnemonic != "b" or idx + 1 >= len(instructions):
            return False
        return instr.mnemonic == "b" \
            and instr.operands[0].value.imm == instructions[idx + 1].address

    def ff_to_cond_instr(search_state: MatchState) -> MatchState:
        branches = BRANCH_SELECT_INSTR
        fallbacks = ("str", "stur")
        fallback_idx = -1
        and_idx = -1

        idx = search_state.instr_idx
        while idx < len(instructions):
            mnem = instructions[idx].mnemonic

            if mnem in branches:
                return search_state.derive(instr_idx=idx)

            if mnem.startswith(fallbacks):
                fallback_idx = idx

            if mnem == "and" and and_idx == -1:
                and_idx = idx

            # stop on exit of this block
            if mnem in END_OF_BLOCK_INSTR:
                # Several 'b pc+4' in a row are empty blocks, they
                # does not end the expression, and should not be stopped on
                skip = idx
                while skip < len(instructions) and is_nop_branch(skip):
                    skip += 1
                if skip - idx < 2:
                    break
                idx = skip
                continue

            idx += 1

        if fallback_idx != -1:
            return search_state.derive(instr_idx=fallback_idx)

        if and_idx != -1:
            return search_state.derive(instr_idx=and_idx)

        return search_state

    ret: list[TracePoint] = []

    def _handle_inlined_fcall(operand: SAST, state: MatchState):
        # Find inline function and fast forwards to its end
        fname = operand.fname.name
        TRACE_MATCH(
            f"Looking for range for inlined function {fname}, presented with range {instructions[state.instr_idx].address:x} - {instructions[-1].address:x}"
        )
        for inline in inlines:
            if inline.name == fname:
                TRACE_MATCH(f"  Found candidate {inline}")
                # Find idx for start address
                for idx in range(state.instr_idx, len(instructions)):
                    if inline.low_addr <= instructions[idx].address <= inline.high_addr:
                        TRACE_MATCH(
                            f"  Found start of inlined function at addr {instructions[idx].address:#x}")
                        break
                    else:
                        continue
                else:
                    # Last resort: sometimes inline ends right before the expression
                    # is_pci_passthrough_enabled() in domU_assign_pci_device() is great example
                    if inline.high_addr + 4 == instructions[0].address:
                        TRACE_CU(f"Using {inline.name} as last resort")
                        target_reg = get_instr_reg_operand(instructions[0], 0)
                        return state.derive(instr_idx=0, target_reg=target_reg, partial=False)
                    else:
                        continue
                    # Find idx for end address
                for idx in range(idx, len(instructions)):
                    if instructions[idx].address == inline.high_addr:
                        if instructions[idx].mnemonic == "bl":
                            # Tailcall optimisatation, thanks LLVM!
                            return state.derive(instr_idx=idx + 1, target_reg="x0", partial=False)
                        target_reg = get_instr_reg_operand(instructions[idx], 0)
                        return state.derive(instr_idx=idx + 1, target_reg=target_reg, partial=False)
                raise Exception("End of inlined function is past expression range?")
        raise Exception(
            f"Could not find inlined function {fname} new {hex(instructions[state.instr_idx].address)} in list of inlines"
        )

    def handle_fcall(operand: SAST, state: MatchState):
        if isinstance(operand.fname, NonBoolVar):
            if is_inlined_function(cu, operand.fname.name):
                return _handle_inlined_fcall(operand, state)

            func_name: str = operand.fname.name
            if func_name.startswith("__builtin_"):
                TRACE_MATCH(f"Removing builtin prefix for {func_name}")
                func_name = func_name.removeprefix("__builtin_")
                if func_name == "bswap32":
                    state = ff_to_instruction(state, ["rev"])
                    return state.derive(target_reg=get_instr_reg_operand(
                        instructions[state.instr_idx], 0)).advance()
            # Try looking in the current CU, in case this is a static function
            func_addr = find_function(cu, func_name)
            if not func_addr:
                # Try looking in in global symbol table
                func_addr = find_symbol(elf, func_name)
                if not func_addr:
                    TRACE_MATCH(f"Can't find address for function {operand.fname.name}, probably pointer")
            for idx in range(state.instr_idx, len(instructions)):
                instr = instructions[idx]
                if (instr.mnemonic == "bl" and func_addr
                        and instr.operands[0].value.imm == func_addr) or (instr.mnemonic == "blr"
                                                                          and not func_addr):
                    instr = instructions[idx + 1]
                    target_reg = "x0"
                    if instr.mnemonic == "ldr":
                        # Match ldr x8, [sp, #offset] if we saw store to that pos earlier
                        base_reg = get_instr_operand_base_reg(instr, 1)
                        reg_offset = get_instr_operand_offset(instr, 1)
                        for idx2 in range(idx - 1, max(idx - 4, -1), -1):
                            instr2 = instructions[idx2]
                            if instr2.mnemonic == "str" and get_instr_operand_base_reg(
                                    instr2, 1) == base_reg and get_instr_operand_offset(
                                        instr2, 1) == reg_offset:
                                idx += 1
                                break
                    if instr.mnemonic == "mov":
                        # Match mov w8, w0
                        idx += 1
                        target_reg = get_instr_reg_operand(instructions[idx], 0)
                    return state.derive(instr_idx=idx + 1, target_reg=target_reg, partial=False)
            else:
                raise MatchError("Can't find function call")
        else:
            # Handle function pointer calls, e.g. MemberExpr like entry->matches()
            for idx in range(state.instr_idx, len(instructions)):
                instr = instructions[idx]
                if instr.mnemonic in ("blr", "bl"):
                    next_idx = idx + 1
                    if next_idx < len(instructions) and instructions[next_idx].mnemonic == "ldr":
                        next_idx += 1
                    return state.derive(instr_idx=next_idx, target_reg="x0", partial=False)
            raise MatchError(f"Can't find function pointer call instruction for {operand.fname}")

    def handle_int_const(value: int, state: MatchState):
        if value in (None, 0, 1, 0x1f, 4294967295, 2147483647):
            cond_instr = ff_to_cond_instr(state)
            instr = instructions[cond_instr.instr_idx]
            if instr.mnemonic in ("cbnz", "cbz", "tbz", "tbnz", "cset"):
                TRACE_MATCH(f"  found {instr}, passing control to caller")
                # Let caller handle that case
                return cond_instr.derive(instr_idx=cond_instr.instr_idx, int_const=value, landed_on_branch=True)

        # Clean up indicator
        state = state.derive(landed_on_branch = False)
        # Try to feed forward (for simple cases at least)
        if state.partial or not value:
            state = ff_to_instruction(state, ["subs", "adds"])

        instr = instructions[state.instr_idx]
        match instr.mnemonic:
            case "subs" | "adds":
                # TODO: We need to simplify expressions first.
                # Like <IntLiteral 8> * <IntLiteral 8> == <IntLiteral 64>
                # match_sub_instr(instructions[state.instr_idx],
                #                 state.target_reg, value)
                adds = instr.mnemonic == "adds"
                return state.derive(instr_idx=state.instr_idx + 1, partial=False, int_const=value, adds=adds)
            case "mov" | "movz":
                # match_instr_const_operand(instr, 1, value)
                return state.derive(instr_idx=state.instr_idx + 1,
                                    target_reg=get_instr_reg_operand(instr, 0),
                                    int_const=value)
            case "ubfx" if value == 0:
                # Bitfield compared against zero
                return state.derive(int_const=value)
            case "lsr" if value == 0:
                # Comparison against zero: this is the sign test of 'x < 0'.
                # Leave the 'lsr' in place for the caller's is_sign_test().
                return state.derive(int_const=value)
            case "lsr" | "asr":
                # TODO: See above
                # match_instr_const_operand(instr, 2, value)
                return state.derive(instr_idx=state.instr_idx + 1,
                                    target_reg=get_instr_reg_operand(instr, 0),
                                    int_const=value)
            case "ands" | "bics":
                # TODO: See above
                # match_instr_const_operand(instr, 2, value)
                return state.derive(instr_idx=state.instr_idx + 1,
                                    target_reg=get_instr_reg_operand(instr, 0),
                                    int_const=value)
            case mnemonic:
                if mnemonic in ("cbnz", "cbz", "tbz", "tbnz", "cset"):
                    return state.derive(int_const=value, landed_on_branch=True)
                if mnemonic == "mvn" and value == 0:
                    return state.derive(instr_idx=state.instr_idx + 1)
                raise MatchError(f"Don't know how to handle {mnemonic}")

    def handle_variable(operand: SAST, state: MatchState):
        global LAST_SEEN_VAR
        TRACE_MATCH(f"Handling variable {operand.name}")
        v = get_variable_at_loc(cu, instructions[state.instr_idx].address, operand.name)
        if not v:
            v = get_global_variable(elf, operand.name)
            if not v:
                instr = instructions[state.instr_idx]
                if not _func_declares_name(cu, instr.address, operand.name) and \
                    instr.mnemonic.startswith("ldr"):
                    TRACE_MATCH(f"No data for {operand.name} in debug info, accepting read at 0x{instr.address:x}")
                    LAST_SEEN_VAR = operand.name
                    return state.derive(instr_idx=state.instr_idx + 1,
                                        target_reg=aarch64_reg_name(instr.operands[0].reg))
                raise MatchError(
                    f"Can't find variable {operand.name} near address 0x{instructions[state.instr_idx].address:x}"
                )
        match v.op_type:
            case "DW_OP_fbreg":
                match v.frame_base:
                    case "DW_OP_reg31":
                        target_reg = "sp"
                    case "DW_OP_reg29":
                        target_reg = "x29"
                    case _:
                        raise Exception(f"TODO: Match reg {v.frame_base}")
                # Special case for RELOC_HIDE()
                if operand.name == "__ptr":
                    state = ff_to_instruction(state, ["mrs"])
                    if instructions[state.instr_idx].mnemonic == "mrs":
                        state = state.derive(saw_per_cpu=True).advance()
                    return state
                offset = v.arg
                instr = instructions[state.instr_idx]
                try:
                    match_instr_read_mem_operand(instr, 1, target_reg, offset)
                except MatchError:
                    if state.last_seen_var and state.last_seen_var == operand.name:
                        # This handles clang optimisation of var->field1 == var->field2
                        TRACE_MATCH(
                            f"   last seen variable {state.last_seen_var} at {instructions[state.instr_idx].address:x}"
                        )
                        return state
                    if state.partial and (instr.mnemonic in END_OF_BLOCK_INSTR or
                        instr.mnemonic in ("subs", "adds")):
                        TRACE_MATCH(f"Found {instr.mnemonic} at {instr.address:x}")
                        return state
                    raise
                TRACE_MATCH(f"  Found read at 0x{instr.address:x}")
                return state.derive(instr_idx=state.instr_idx + 1,
                                    target_reg=aarch64_reg_name(instr.operands[0].reg),
                                    last_seen_var=operand.name)
            case "DW_OP_addrx" | "DW_OP_abs_addr":
                if v.op_type == "DW_OP_addrx":
                    abs_addr = cu.dwarfinfo.get_addr(cu, v.arg)
                else:
                    abs_addr = v.arg
                TRACE_MATCH(f"Global variable offset is {abs_addr:x}")
                state = ff_to_instruction(state, ["adrp", "adr", "ldr", "ldur", "ldrb",
                                                  "ldrh", "ldrsw", "ldp", "ldursw"])
                instr = instructions[state.instr_idx]
                match instr.mnemonic:
                    case "adrp":
                        offset = get_adrp_addr(instr)
                        reg = get_instr_reg_operand(instr, 0)
                        rem = abs_addr - offset
                        instr = instructions[state.instr_idx + 1]
                        if instr.mnemonic != "add":
                            match_instr_read_mem_operand(instr, 1, reg, rem)
                            TRACE_MATCH(f"  Found read at 0x{instr.address:x}")
                            LAST_SEEN_VAR = operand.name
                            return state.derive(instr_idx=state.instr_idx + 2,
                                                target_reg=aarch64_reg_name(instr.operands[0].reg))
                        else:
                            # Pointers...
                            match_instr_const_operand(instr, 2, rem)
                            TRACE_MATCH(f"  Found read at 0x{instr.address:x}")
                            LAST_SEEN_VAR = operand.name
                            return state.derive(instr_idx=state.instr_idx + 2,
                                                target_reg=aarch64_reg_name(instr.operands[0].reg))

                    case "adr":
                        match_instr_const_operand(instr, 1, abs_addr)
                        reg = get_instr_reg_operand(instr, 0)
                        TRACE_MATCH(f"  Found read at 0x{instr.address:x}")
                        return state.derive(instr_idx=state.instr_idx + 1, target_reg=reg)
                    case mnemonic if mnemonic.startswith("ld"):
                        # This is a hack to handle compiler optimisation
                        return state.derive(instr_idx=state.instr_idx + 1,
                                            target_reg=aarch64_reg_name(instr.operands[0].reg),
                                            last_seen_var=operand.name)

                    case mnemonic:
                        if LAST_SEEN_VAR == operand.name:
                            # This handles clang optimisation of multiple access to the same variable
                            TRACE_MATCH(
                                f"   last seen variable {LAST_SEEN_VAR} at {instructions[state.instr_idx].address:x}"
                            )
                            return state
                        if _is_const_global(cu, operand.name):
                            TRACE_MATCH(f"  {operand.name} is const, assuming folded")
                            return state
                        raise MatchError(f"Don't know how to handle {mnemonic} (addrx)")

            case "DW_OP_breg31":
                TRACE_MATCH("  DW_OP_breg31 aka SP")
                # Special case for RELOC_HIDE()
                if operand.name == "__ptr":
                    state = ff_to_instruction(state, ["mrs"])
                    if instructions[state.instr_idx].mnemonic == "mrs":
                        state = state.derive(saw_per_cpu=True).advance()
                    return state
                target_reg = "sp"
                offset = v.arg
                instr = instructions[state.instr_idx]
                try:
                    match_instr_read_mem_operand(instr, 1, target_reg, offset)
                except MatchError:
                    if bool_is_already_in_reg(state, target_reg, offset):
                        TRACE_MATCH(f"  {operand.name} is already in a register "
                                    f"at 0x{instr.address:x}")
                        return state
                    if state.partial and (instr.mnemonic in END_OF_BLOCK_INSTR or
                        instr.mnemonic in ("subs", "adds")):
                        TRACE_MATCH(f"Found {instr.mnemonic} at {instr.address:x}")
                        return state
                    raise
                TRACE_MATCH(f"  Found read at 0x{instr.address:x}")
                return state.derive(instr_idx=state.instr_idx + 1,
                                    target_reg=aarch64_reg_name(instr.operands[0].reg))
            case _:
                raise Exception(f"Unknown var op {v.op_type}")

    @fuzzy_matcher
    def handle_operand(operand: SAST, state: MatchState):
        state = match_optional_nop(state)
        TRACE_MATCH(f"handle_operand {type(operand)}")
        match operand:
            case BoolVar() | NonBoolVar():
                return handle_variable(operand, state)
            case IntLiteral():
                TRACE_MATCH(
                    f"Handling int const '{operand.value}' for reg {state.target_reg} at {instructions[state.instr_idx].address:x}"
                )
                # Nothing good will come from the first Int constant in complex expr
                if isinstance(operand.parent, NonBoolExpression) and len(
                        operand.parent.operands) > 1 and operand == operand.parent.operands[0]:
                    return ff_to_cond_instr(state)
                return handle_int_const(operand.value, state)
            case EnumConst():
                TRACE_MATCH(
                    f"Handling enum constant '{operand.value}' for reg {state.target_reg} at {instructions[state.instr_idx].address:x}"
                )
                val = get_enum_value(cu, operand.value)
                TRACE_MATCH(f"   enum value is {val}")
                if val == None:
                    raise Exception(f"Can't find integer value for enum {operand.value}")
                return handle_int_const(val, state)
            case SizeOf():
                TRACE_MATCH(
                    f"Handling sizeof({operand.argtype}) for reg {state.target_reg} at {instructions[state.instr_idx].address:x}"
                )
                val = get_sizeof(cu, operand.argtype)
                if val == None:
                    log.warning(f"Can't find integer value for sizeof({operand.argtype})")
                return handle_int_const(val, state)

            case BoolExpression():
                return recurse(operand, state)
            case ArraySubscript():
                new_state = handle_operand(operand.array, state)
                return new_state.derive(partial=True)
            case CCast():
                new_state = handle_operand(operand.casted, state)
                return new_state.derive(instr_idx=new_state.instr_idx + 1, partial=False)
            case MemberExpr():
                # Just do the fuzzy matching and hope for best
                state = handle_operand(operand.left, state)
                TRACE_MATCH(f"   member_expr target reg = {state.target_reg}")
                if instructions[state.instr_idx].mnemonic.startswith("ldr") and operand.arrow:
                    TRACE_MATCH("  found another ldr, advancing pointer")
                    state = state.advance()
                return state.derive(partial=True)
            case FCall():
                return handle_fcall(operand, state)
            case NonBoolExpression():
                match operand.opcode:
                    case "=":
                        new_state = handle_operand(operand.operands[1], state)
                    case "-":
                        new_state = handle_operand(operand.operands[0], state)
                    case "~":
                        new_state = state
                    case "*":
                        new_state = handle_operand(operand.operands[0], state)
                        if len(operand.operands) == 1:
                            TRACE_MATCH("  handling dereference")
                            if instructions[new_state.instr_idx].mnemonic.startswith("ldr"):
                                new_state = new_state.advance()
                    case "&":
                        new_state = handle_operand(operand.operands[0], state)
                        if len(operand.operands) == 1:
                            TRACE_MATCH("  handling reference")
                            if instructions[new_state.instr_idx].mnemonic.startswith("add"):
                                new_state = new_state.advance()
                    case _:
                        new_state = handle_operand(operand.operands[0], state)
                return new_state.derive(partial=True)
                pass
            case _:
                raise Exception(f"Don't know what to do with operand {operand}")

    def cond_is_inlined_cmp(operand: SAST) -> bool:
        if isinstance(operand, BoolExpression) and \
           operand.op == BoolExpression.OP_IMPLICIT_CAST:
            operand = operand.a
        return type(operand).__name__ == "FCall" and \
               isinstance(operand.fname, NonBoolVar) and \
               is_inlined_function(cu, operand.fname.name)

    def const_branch_at(idx: int) -> bool:
        """Whether the branch at idx tests a register holding a constant"""
        if instructions[idx].mnemonic not in ("tbz", "tbnz", "cbz", "cbnz"):
            return False
        reg = get_instr_reg_operand(instructions[idx], 0)

        prev = instructions[:idx]
        if not prev:
            start = instructions[0].address
            try:
                data = get_code_for_range(elf, start - 32, start - 4)
                prev = list(dis.disasm(data, start - 32))
            except Exception:
                return False

        for instr in reversed(prev):
            if instr.mnemonic == "b":
                return False
            if not reg_cmp(get_instr_reg_operand(instr, 0), reg):
                continue
            if instr.mnemonic not in ("mov", "movz", "movn"):
                return False
            last = instr.operands[-1]
            return last.type == capstone.arm64_const.ARM64_OP_IMM or \
                instr.reg_name(last.reg) in ("wzr", "xzr")
        return False

    def handle_and_or(e: BoolExpression, state: MatchState) -> MatchState:
        if e.a.is_const():
            new_state = state
            if const_branch_at(new_state.instr_idx):
                new_state.instr_idx += 2
        elif isinstance(e.a, BoolExpression):
            new_state = handle_operand(e.a, state)
            new_state = match_optional_store(new_state)
        else:
            new_state = state

        if not isinstance(e.a, BoolExpression) and not e.a.is_const():
            # might need to skip inlined func body
            if type(e.a).__name__ == "FCall":
                new_state = handle_operand(e.a, new_state)

            new_state = ff_to_cond_instr(new_state)

            match instructions[new_state.instr_idx].mnemonic:
                case "tbz":
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address, True, e.a))
                    new_state.instr_idx += 2
                case "tbnz":
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address, False, e.a))
                    new_state.instr_idx += 2
                case "cbz":
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address, True, e.a))
                    new_state.instr_idx += 2
                case "cbnz":
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address, False, e.a))
                    new_state.instr_idx += 2
                case "b.eq" | "b.ne":
                    inverted = instructions[new_state.instr_idx].mnemonic == "b.eq"
                    if cond_is_inlined_cmp(e.a):
                        inverted = not inverted
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address,
                                          inverted, e.a))
                    new_state.instr_idx += 2
                case mnemonic:
                    raise MatchError(
                    f"Expected tb(n)z, cb(n)z, but found {instructions[new_state.instr_idx].mnemonic}"
                    )

        if e.a.is_const():
            TRACE_MATCH("Skipping const argument A")
            TRACE_MATCH(f"{e.a=} {e.a.is_const()=} {e.a.get_const_val()=}")
            assert (e.a.get_const_val() == True and e.op == BoolExpression.OP_AND) or \
                (e.a.get_const_val() == False and e.op == BoolExpression.OP_OR)

        if e.b.is_const():
            TRACE_MATCH("Ignoring const value as part of AND/OR expression")
            return new_state

        op_b_is_implicit_cast = isinstance(
            e.b, BoolExpression) and e.b.op == BoolExpression.OP_IMPLICIT_CAST

        if isinstance(e.b, BoolExpression) and not op_b_is_implicit_cast:
            new_state = handle_operand(e.b, new_state)
            new_state = match_optional_store(new_state)

        if not isinstance(e.b, BoolExpression) or op_b_is_implicit_cast:
            # might need to skip inlined func body
            if type(e.b).__name__ == "FCall":
                new_state = handle_operand(e.b, new_state)

            new_state = ff_to_cond_instr(new_state)

            match instructions[new_state.instr_idx].mnemonic:
                case "tbz":
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address, True, e.b))
                    new_state.instr_idx += 2
                case "tbnz":
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address, False, e.b))
                    new_state.instr_idx += 2
                case "cbz":
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address, True, e.b))
                    new_state.instr_idx += 2
                case "cbnz":
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address, False, e.b))
                    new_state.instr_idx += 2
                case "b.eq" | "b.ne":
                    inverted = instructions[new_state.instr_idx].mnemonic == "b.eq"
                    if cond_is_inlined_cmp(e.b):
                        inverted = not inverted
                    match_tail_branch(instructions, new_state.instr_idx)
                    ret.append(TracePoint(instructions[new_state.instr_idx].address,
                                          inverted, e.b))
                    new_state.instr_idx += 2
                case "and" if new_state.instr_idx + 1 < len(instructions):
                    instr = instructions[new_state.instr_idx]
                    reg = get_instr_reg_operand(instr, 0)
                    ret.append(TracePoint(instructions[new_state.instr_idx + 1].address,
                                          False, e.b, reg=reg))
                    new_state.instr_idx += 1
                case mnemonic:
                    if mnemonic == "b":
                        prev = new_state.instr_idx - 1
                        if prev < 0 or instructions[prev].mnemonic not in ("str", "stur") \
                           or not reg_cmp(get_instr_reg_operand(instructions[prev], 0),
                                          new_state.target_reg):
                            raise MatchError(
                                f"Expected tb(n)z, cb(n)z, b.eq, b.ne but found {mnemonic}")
                        ret.append(TracePoint(instructions[prev].address, False, e.b))
                        new_state.instr_idx += 1
                        return new_state
                    TRACE_MATCH(
                        f"Didn't found conditional op, instead got  {mnemonic} at {instructions[new_state.instr_idx].address:x}"
                    )
                    if not mnemonic.startswith(("str", "stur")) and \
                       mnemonic not in ("cset", "csel", "csinc", "csinv", "csneg"):
                        raise MatchError(
                            f"No traceable instruction for the condition, found {mnemonic}")
                    ret.append(TracePoint(instructions[new_state.instr_idx].address, False, e.b))
                    new_state.instr_idx += 1

                    if new_state.instr_idx < len(instructions) and \
                       instructions[new_state.instr_idx].mnemonic == "b":
                        new_state.instr_idx += 1
                    elif new_state.instr_idx + 1 < len(instructions) and \
                         instructions[new_state.instr_idx].mnemonic == "str" and \
                         instructions[new_state.instr_idx + 1].mnemonic == "b":
                        new_state.instr_idx += 2

        return new_state

    def handle_lt_gt_op(e: BoolExpression, state: MatchState) -> MatchState:
        # TODO: Handle differences in LT, LE, GT, GE
        op1_state = handle_operand(e.a, state)
        op1_state = match_optional_store(op1_state)

        if isinstance(e.b, NonBoolExpression) and e.b.opcode == "~" \
        and len(e.b.operands) == 1 and isinstance(e.b.operands[0], IntLiteral):
            op2_state = handle_int_const(~e.b.operands[0].value, op1_state)
        else:
            op2_state = handle_operand(e.b, op1_state)

        new_state = op2_state

        def operand_is_const(operand: SAST) -> bool:
            """Whether an operand is built only from compile time constants"""
            if isinstance(operand, (IntLiteral, SizeOf, EnumConst)):
                return True
            if isinstance(operand, NonBoolExpression):
                return all(operand_is_const(o) for o in operand.operands)
            return False

        def cmp_to_imm(instructions, idx) -> bool:
            """Check whether compare was to immediate value or not"""
            if operand_is_const(e.b):
                return True
            for curr in range(1, len(instructions)):
                if idx - curr < 0:
                    break
                instr = instructions[idx - curr]
                if instr.mnemonic in ("subs", "adds", "ands"):
                    # there is no sense in 'ands' operands swap
                    if instr.mnemonic == "ands":
                        return True

                    ops = instr.operands
                    return ops[-1].type == capstone.arm64_const.ARM64_OP_IMM
                if instr.mnemonic in END_OF_BLOCK_INSTR:
                    break

            return False

        def is_sign_test(e: BoolExpression, idx: int) -> bool:
            """Check whether insns may be testing 'X < 0' or 'x >= 0', by checking sign bit"""
            if e.op not in (BoolExpression.OP_LT, BoolExpression.OP_GE):
                return False
            if not isinstance(e.b, IntLiteral) or e.b.value != 0:
                return False

            has_mvn = idx > 0 and instructions[idx - 1].mnemonic == "mvn"
            computed_op = BoolExpression.OP_GE if has_mvn else BoolExpression.OP_LT
            if e.op != computed_op:
                return False

            instr = instructions[idx]
            reg = get_instr_reg_operand(instr, 0)
            width = 64 if reg.startswith("x") else 32
            try:
                match_instr_const_operand(instr, 2, width - 1)
            except MatchError:
                return False
            return True

        op_is_gt_ge = (e.op == BoolExpression.OP_GT or e.op == BoolExpression.OP_GE)

        new_state = match_optional_store(new_state)
        new_state = match_optional_zero_mov(new_state)

        # Sometimes clang may use csel for ariphmetic operations,
        # followed by actual b.cond insn. Although for ternaries csel/cset are
        # common, so it can't be ignored completely. Thus try to find b.cond
        # first and only use cond select instructions as a fallback
        BRANCH_INSN = [ "b.lt", "b.le", "b.ls", "b.lo", "b.gt", "b.ge", "b.hs",
                        "b.hi", "tbnz", "cbnz", "tbz", "cbz" ]
        CSET_INSN = ["cset", "csel", "csinc", "cinc"]
        search_state = ff_to_instruction(new_state, BRANCH_INSN, {"csel"})

        if instructions[search_state.instr_idx].mnemonic in BRANCH_INSN:
            new_state = search_state
        else:
            new_state = ff_to_instruction(new_state, CSET_INSN)

        while instructions[new_state.instr_idx].mnemonic == "subs":
            # We need subs op if it is not handled by IntLiteral() handler
            match_sub_instr_regs(instructions[new_state.instr_idx], op1_state.target_reg,
                                 op2_state.target_reg)
            new_state.instr_idx += 1
        if instructions[new_state.instr_idx].mnemonic == "str":
            # Sometimes compiler mixes comparison ops and load/stores, like this:
            # a000035dd1c:   b9403fe9        ldr     w9, [sp, #60]
            # a000035dd20:   b9403bea        ldr     w10, [sp, #56]
            # a000035dd24:   2a1f03e8        mov     w8, wzr
            # a000035dd28:   6b0a0129        subs    w9, w9, w10
            # a000035dd2c:   b90017e8        str     w8, [sp, #20]
            # a000035dd30:   54000122        b.cs    a000035dd54  // b.hs, b.nlast
            new_state.instr_idx += 1

        match instructions[new_state.instr_idx].mnemonic:
            case "b.lt" | "b.le" | "b.ls" | "b.lo" | "cbz":
                inverted = op_is_gt_ge

                mnemonic = instructions[new_state.instr_idx].mnemonic
                if not cmp_to_imm(instructions, new_state.instr_idx) and \
                   ((e.op == BoolExpression.OP_LE and mnemonic in ("b.lt", "b.lo")) or \
                    (e.op == BoolExpression.OP_LT and mnemonic in ("b.le", "b.ls"))):
                    inverted = not inverted

                match_tail_branch(instructions, new_state.instr_idx)
                ret.append(TracePoint(instructions[new_state.instr_idx].address, inverted, e))
            case "b.gt" | "b.ge" | "b.hs" | "b.hi" | "b.ne" | "cbnz":
                inverted = not op_is_gt_ge

                mnemonic = instructions[new_state.instr_idx].mnemonic
                if not cmp_to_imm(instructions, new_state.instr_idx) and \
                   ((e.op == BoolExpression.OP_GE and mnemonic in ("b.gt", "b.hi")) or \
                   (e.op == BoolExpression.OP_GT and mnemonic in ("b.ge", "b.hs"))):
                    inverted = not inverted

                match_tail_branch(instructions, new_state.instr_idx)
                ret.append(TracePoint(instructions[new_state.instr_idx].address, inverted, e))
            case "tbnz":
                is_sign_check = int_const_value(e.b) in (0, -1)
                inverted = op_is_gt_ge if is_sign_check else (not op_is_gt_ge)
                match_tail_branch(instructions, new_state.instr_idx)
                ret.append(TracePoint(instructions[new_state.instr_idx].address, inverted, e))
            case "tbz":
                is_sign_check = int_const_value(e.b) in (0, -1)
                inverted = (not op_is_gt_ge) if is_sign_check else op_is_gt_ge
                match_tail_branch(instructions, new_state.instr_idx)
                ret.append(TracePoint(instructions[new_state.instr_idx].address, inverted, e))
            case "b.eq" if new_state.adds:
                inverted = not op_is_gt_ge
                match_tail_branch(instructions, new_state.instr_idx)
                ret.append(TracePoint(instructions[new_state.instr_idx].address,
                                      inverted, e))
            case "cset" | "csel" | "csinc" | "cinc":
                # TBD: Match cset condition flags
                instr = instructions[new_state.instr_idx]
                ret.append(TracePoint(instr.address, False, e))
                return new_state.advance()
            case "lsr" if is_sign_test(e, new_state.instr_idx):
                if new_state.instr_idx + 1 >= len(instructions):
                    raise MatchError("Found 'lsr' sign test, can't set tp on next insn")

                reg = get_instr_reg_operand(instructions[new_state.instr_idx], 0)
                ret.append(TracePoint(instructions[new_state.instr_idx + 1].address,
                                            False, e, reg=reg))
                return new_state.advance()
            case _:
                raise MatchError(
                    f"Expected b.lt or b.ge, but found {instructions[new_state.instr_idx].mnemonic}"
                )
        return new_state.advance(2)

    @fuzzy_matcher
    def handle_implicit_cast_tail(e: BoolExpression, state: MatchState) -> MatchState:
        if isinstance(e.a, BoolExpression):
            return state

        match instructions[state.instr_idx].mnemonic:
            case "tbz" | "cbz":
                match_tail_branch(instructions, state.instr_idx)
                ret.append(TracePoint(instructions[state.instr_idx].address, True, e))
                return state.advance(2)
            case "cbnz" | "tbnz":
                match_tail_branch(instructions, state.instr_idx)
                ret.append(TracePoint(instructions[state.instr_idx].address, False, e))
                return state.advance(2)
            case "b.eq" | "b.ne":
                inverted = instructions[state.instr_idx].mnemonic == "b.eq"
                if cond_is_inlined_cmp(e.a):
                    inverted = not inverted
                match_tail_branch(instructions, state.instr_idx)
                ret.append(TracePoint(instructions[state.instr_idx].address, inverted, e))
                return state.advance(2)
            case "csel" | "csinc" | "cset" | "cinc" | "csetm" | "csinv":
                instr = instructions[state.instr_idx]
                cc_str = instr.op_str.split(',')[-1].strip().lower()
                if cc_str == "eq":
                    ret.append(TracePoint(instr.address, True, e))
                else:
                    ret.append(TracePoint(instr.address, False, e))
                return state.advance()
            case "ubfx":
                # only match 'ubfx' if it extracts single bit
                match_instr_const_operand(instructions[state.instr_idx], 3, 1)

                if state.instr_idx + 1 >= len(instructions):
                    raise MatchError("Can't set tracepoint on ubfx, no next instr")

                reg = get_instr_reg_operand(instructions[state.instr_idx], 0)

                if instructions[state.instr_idx + 1].mnemonic in BRANCH_SELECT_INSTR:
                    return handle_implicit_cast_tail(e, state.advance(1))

                ret.append(TracePoint(instructions[state.instr_idx + 1].address, False, e, reg=reg))
                return state.advance(1)
            case "and":
                if not instructions[state.instr_idx + 1].mnemonic.startswith(
                        ("str", "stur")):
                    instr = instructions[state.instr_idx]
                    match_instr_const_operand(instr, 2, 1)

                    if state.instr_idx + 1 >= len(instructions):
                        raise MatchError("Can't set tracepoint on and, no next instr")

                    reg = get_instr_reg_operand(instr, 0)

                    if instructions[state.instr_idx + 1].mnemonic in BRANCH_SELECT_INSTR:
                        return handle_implicit_cast_tail(e, state.advance(1))

                    ret.append(
                        TracePoint(instructions[state.instr_idx + 1].address, False, e, reg=reg))
                    return state.advance()

                if instructions[state.instr_idx + 1].mnemonic not in ("str", "stur"):
                    raise MatchError("Found implicit cast try with and, but without store")

                if instructions[state.instr_idx + 2].mnemonic in ("cbz", "cbnz", "tbz", "tbnz" ) or \
                   instructions[state.instr_idx + 2].mnemonic.startswith("b."):
                    raise MatchError("Found branch on stored value, ignore this store")

                ret.append(TracePoint(instructions[state.instr_idx + 1].address, False, e))
                return state.advance(2)
            case "bic" if state.instr_idx == 0:
                instr = instructions[state.instr_idx]
                reg = get_instr_reg_operand(instr, 2)
                ret.append(TracePoint(instr.address, False, e, reg=reg))
                return state.advance()
            case "orr":
                if instructions[state.instr_idx + 1].mnemonic != "str":
                    raise MatchError("Found implicit cast try with orr, but without store")
                instr = instructions[state.instr_idx]
                reg = get_instr_reg_operand(instr, 2)
                ret.append(TracePoint(instr.address, False, e, reg=reg))
                return state.advance()
            case mnemonic:
                if not state.implicit_cast_one_more_try and state.instr_idx > 0:
                    # Try previous instruction as inlines sometimes span to
                    # part that makes a cast
                    return handle_implicit_cast_tail(
                        e,
                        state.advance(-1).derive(implicit_cast_one_more_try=True))
                raise MatchError(
                    f"Don't know how to handle implicit bool cast instruction {mnemonic}")

    def inlined_ret_folded(operand: SAST, idx: int) -> bool:
        if not isinstance(operand, FCall) or not isinstance(operand.fname, NonBoolVar):
            return False
        prev = instructions[idx - 1]
        if not prev.mnemonic.startswith(("ldr", "ldur")):
            return False
        return any(inline.name == operand.fname.name and inline.high_addr == prev.address
                   for inline in inlines)

    @fuzzy_matcher
    def handle_op_not_tail(e: BoolExpression, state: MatchState) -> MatchState:
        # Return early if we are not trying to handle top-level NOT expression
        if isinstance(e.a, BoolExpression):
            return state
        state = ff_to_instruction(
            state, ["cbnz", "tbnz", "b.ne", "cset", "csel", "tbz", "cbz", "b.eq", "eor", "bic"])

        match instructions[state.instr_idx].mnemonic:
            case "cbnz" | "tbnz" | "b.ne":
                match_tail_branch(instructions, state.instr_idx)
                ret.append(TracePoint(instructions[state.instr_idx].address, False, e.a))
                return state.advance(2).derive(partial=True)
            case "tbz" | "cbz" | "b.eq":
                match_tail_branch(instructions, state.instr_idx)
                inverted = not inlined_ret_folded(e.a, state.instr_idx)
                ret.append(TracePoint(instructions[state.instr_idx].address, inverted, e.a))
                return state.advance(2).derive(partial=True)
            case "eor" | "bic":
                instr = instructions[state.instr_idx]
                if instr.mnemonic == "eor":
                    reg = get_instr_reg_operand(instr, 1)
                else:
                    reg = get_instr_reg_operand(instr, 2)

                ret.append(TracePoint(instr.address, False, e.a, reg=reg))
                return state.advance().derive(partial=True)
            case "cset" | "csel":
                instr = instructions[state.instr_idx]

                cond = instr.op_str.split(',')[-1].strip().lower()
                ret.append(TracePoint(instructions[state.instr_idx].address,
                                      cond == "eq", e.a))
                return state.advance().derive(partial=True)
            case "mvn":
                instr = instructions[state.instr_idx]
                dst = get_instr_reg_operand(instr, 0)
                for idx in range(state.instr_idx + 1, min(state.instr_idx + 4,
                                                          len(instructions))):
                    if instructions[idx].mnemonic == "ubfiz" and \
                       reg_cmp(get_instr_reg_operand(instructions[idx], 1), dst):
                        break
                else:
                    raise MatchError(f"Expected ubfiz of {dst} after mvn (OP_NOT)")
                reg = get_instr_reg_operand(instr, 1)
                ret.append(TracePoint(instr.address, False, e.a, reg=reg))
                return state.advance(2).derive(partial=True)
            case mnemonic:
                raise MatchError(f"Don't know how to handle {mnemonic} (OP_NOT)")
        return state

    def is_mod_vs_zero_cmp(e: BoolExpression) -> bool:
        """True for 'x % K == 0' and 'x % K != 0' where K is constant"""
        for mod, zero in ((e.a, e.b), (e.b, e.a)):
            if not isinstance(mod, NonBoolExpression) or mod.opcode != "%":
                continue
            if len(mod.operands) < 2 or not isinstance(mod.operands[1], IntLiteral):
                continue
            if isinstance(zero, IntLiteral) and zero.value == 0:
                return True
        return False

    def handle_eq_xor(e: BoolExpression, state: MatchState) -> MatchState:
        inverted: bool = e.op == BoolExpression.OP_XOR
        # TODO: Special case: a == a
        if isinstance(e.a, NonBoolVar) and isinstance(e.b, NonBoolVar) \
           and e.a.name == e.b.name:
            TRACE_MATCH(f"Found case {e.a.name} == {e.b.name}")
            instr = instructions[state.instr_idx]
            if instr.mnemonic == "cbnz":
                ret.append(TracePoint(instructions[state.instr_idx].address, inverted, e))
                match_tail_branch(instructions, state.instr_idx)
                return state.advance(2).derive(target_reg=None, partial=False)

        b_zero = isinstance(e.b, IntLiteral) and e.b.value == 0

        op_a = e.a
        if isinstance(e.a, BoolExpression) and \
           e.a.op == BoolExpression.OP_IMPLICIT_CAST:
            op_a = e.a.a

        op_b = e.b
        if isinstance(e.b, BoolExpression) and \
           e.b.op == BoolExpression.OP_IMPLICIT_CAST:
            op_b = e.b.a

        new_state = handle_operand(op_a, state)
        new_state = match_optional_store(new_state)
        new_state = match_optional_bool_cast(new_state)
        new_state = new_state.derive(landed_on_branch=False)
        new_state = handle_operand(op_b, new_state)
        if not new_state.landed_on_branch:
            new_state = match_optional_bool_cast(new_state)

            new_state = match_optional_zero_mov(new_state)
            new_state = match_optional_mov(new_state)
            new_state = match_optional_mov(new_state)

            #        if new_state.saw_per_cpu:
            new_state = ff_to_instruction(new_state, ["subs", "adds"])

            idx = new_state.instr_idx
            # Optional subs/adds:
            if instructions[idx].mnemonic in ("subs", "adds", "bics", "ands"):
                idx += 1
            # Optional write to variable
            if instructions[idx].mnemonic in ("str", "stur"):
                idx += 1
            new_state.instr_idx = idx
            branches = ["b.eq", "b.ne"]
            if is_mod_vs_zero_cmp(e):
                branches += ["b.hi", "b.ls"]
            selects = ["cset", "csel", "csinc", "cinc", "csetm"]
            search_state = ff_to_instruction(new_state, branches, set(selects))
            if instructions[search_state.instr_idx].mnemonic in branches:
                new_state = search_state
            else:
                new_state = ff_to_instruction(new_state, selects)

        idx = new_state.instr_idx
        TRACE_MATCH(f"{instructions[idx].mnemonic=}")
        match instructions[idx].mnemonic:
            case "b.hi" | "b.ls" if is_mod_vs_zero_cmp(e):
                match_tail_branch(instructions, idx)
                if instructions[idx].mnemonic == "b.hi":
                    inverted = not inverted
                ret.append(TracePoint(instructions[idx].address, inverted, e))
            case "b.eq":
                match_tail_branch(instructions, idx)
                ret.append(TracePoint(instructions[idx].address, inverted, e))
            case "b.ne":
                match_tail_branch(instructions, idx)
                ret.append(TracePoint(instructions[idx].address, not inverted, e))
            case "cbnz":
                match_instr_reg_operand(instructions[idx], 0, new_state.target_reg)
                match_tail_branch(instructions, idx)
                ret.append(TracePoint(instructions[idx].address, not inverted, e))
            case "cbz":
                match_instr_reg_operand(instructions[idx], 0, new_state.target_reg)
                match_tail_branch(instructions, idx)
                ret.append(TracePoint(instructions[idx].address, inverted, e))
            case "tbnz":
                match_instr_reg_operand(instructions[idx], 0, new_state.target_reg)
                match_tail_branch(instructions, idx)

                if not b_zero:
                    inverted = not inverted

                ret.append(TracePoint(instructions[idx].address, not inverted, e))
            case "tbz":
                match_instr_reg_operand(instructions[idx], 0, new_state.target_reg)
                match_tail_branch(instructions, idx)

                if not b_zero:
                    inverted = not inverted

                ret.append(TracePoint(instructions[idx].address, inverted, e))
            case "cset" | "csel" | "csinc" | "cinc" | "csetm":
                instr = instructions[idx]
                cc_str = instr.op_str.split(',')[-1].strip().lower()
                if cc_str == "ne":
                    ret.append(TracePoint(instr.address, not inverted, e))
                else:
                    ret.append(TracePoint(instr.address, inverted, e))
                return new_state.derive(instr_idx=idx + 1)
            case "ubfx":
                # ubfx is used in conditions with bitfield comparsions with '0',
                # so watch its destination on the next insn.
                match_instr_const_operand(instructions[idx], 3, 1)
                if idx + 1 >= len(instructions):
                    raise MatchError("Can't set tracepoint on ubfx, no next instr")
                reg = get_instr_reg_operand(instructions[idx], 0)
                ret.append(TracePoint(instructions[idx + 1].address, not inverted,
                                      e, reg=reg))
                return new_state.derive(instr_idx=idx + 1)
            case _:
                raise MatchError(
                    f"Expected for conditional branch, found {instructions[idx].mnemonic}")

        return new_state.derive(instr_idx=idx + 2)

    @fuzzy_matcher
    def recurse(e: BoolExpression, state: MatchState) -> MatchState:
        TRACE_MATCH(f"Recurse, handling {e} at {e.loc}")
        assert isinstance(e, BoolExpression)
        if e.is_const():
            TRACE_MATCH("Skipping const expression")
            return state
        match e.op:
            case BoolExpression.OP_EQ | BoolExpression.OP_XOR:
                return handle_eq_xor(e, state)
            case BoolExpression.OP_OR:
                return handle_and_or(e, state)
            case BoolExpression.OP_AND:
                return handle_and_or(e, state)
            case BoolExpression.OP_NOT:
                new_state = handle_operand(e.a, state)
                return handle_op_not_tail(e, new_state)
            case BoolExpression.OP_LT | BoolExpression.OP_GT | BoolExpression.OP_GE | BoolExpression.OP_LE:
                return handle_lt_gt_op(e, state)
            case BoolExpression.OP_IMPLICIT_CAST:
                new_state = handle_operand(e.a, state).derive(partial=True)
                return handle_implicit_cast_tail(e, new_state)
            case _:
                raise Exception(f"Don't know what to do with {e} ({e.op})")

    assert (type(expr) == BoolExpression)
    # Try to find matching expression taking into account that it can be not
    # at the beginning of a line
    # TODO: Remove min, this is only for debugging
    recurse(expr, MatchState(0, partial=True))

    if len(ret) != len(expr.get_leafs()):
        global LEAF_MISMATCH_CNT
        LEAF_MISMATCH_CNT += 1
        log.warning(f"{len(ret)} trace points for {len(expr.get_leafs())} "
                    f"conditions at {expr.loc}")

    pprint(ret)

    # Check that we are returning sane data
    if len(ret) != len(expr.get_leafs()):
        raise MatchError(
            f"Found {len(ret)} tracepoints for {len(expr.get_leafs())} conditions in {expr}")

    return ExprTraceInfo(expr, ret)


def load_mcdc_data(expr_file: str) -> dict[str, MCDCExprInfo]:
    with open(expr_file, "rb") as f:
        mcdc_map = pickle.load(f)

    return mcdc_map

FAIL_FAST = False

def main():
    logging.basicConfig(level=logging.DEBUG)
    parser = argparse.ArgumentParser(description="MC/DC Dwarf/AST Matcher")

    parser.add_argument("executable", help="Path to the target executable file")

    parser.add_argument("input_pickle", help="Path to the generated pickle file with AST classes")
    parser.add_argument("output_pickle", help="Path to pickle file to save ExpressionInfo data")
    parser.add_argument("out_plugin_conf", help="Path to pickle file to save ExpressionInfo data")
    parser.add_argument("-c", "--compile_unit", help="Compile Unit to process")
    parser.add_argument("--fail", help="Fail at first error (do not continue)", action="store_true")

    args = parser.parse_args()

    mcdc_data = load_mcdc_data(args.input_pickle)

    global FAIL_FAST
    FAIL_FAST = args.fail

    trace_info = process_elf(args.executable, mcdc_data, args.compile_unit)

    log.info(f"Created {len(trace_info)} tracepoint objects")
    with open(args.out_plugin_conf, "wt") as out:
        out.write(f"; ELF name: {args.executable}\n")
        for eti in trace_info:
            out.write(eti.format())

    with open(args.output_pickle, "wb") as fp:
        pickle.dump(trace_info, fp)

    log.info(f"FAIL_COUNTER = {FAIL_COUNTER}")
    log.info(f"LEAF_MISMATCH_CNT = {LEAF_MISMATCH_CNT}")
    log.info(f"ELF_RANGE_FAIL_CNT = {ELF_RANGE_FAIL_CNT}")
    log.info(f"SIZEOF_NONE_CNT (included in FAIL_COUNTER) = {SIZEOF_NONE_CNT}")
    log.info(f"CODE_OUT_OF_SECTION = {CODE_OUT_OF_SECTION}")

if __name__ == "__main__":
    main()
