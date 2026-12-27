# -*- coding: utf-8 -*-
"""ARM64 disassembler helper for ``libUE4.so`` (modeled after ``api-meoz/lgrgs_api/analysis/disasm_so.py``)."""
from __future__ import annotations

import sys
import capstone


def disasm_range(so_path: str, start_vaddr: int, end_vaddr: int, vaddr_bias: int = 0x4000) -> None:
    start_off = start_vaddr - vaddr_bias
    size = end_vaddr - start_vaddr
    with open(so_path, "rb") as f:
        f.seek(start_off)
        code = f.read(size)
        f.seek(0)
        rodata = f.read(0x1005000)

    md = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM)
    last_adrp = {}
    for insn in md.disasm(code, start_vaddr):
        note = ""
        if insn.mnemonic == "adrp":
            parts = insn.op_str.split(",")
            reg = parts[0].strip()
            page = int(parts[1].strip().lstrip("#"), 16)
            last_adrp[reg] = page
        elif insn.mnemonic == "add" and ", #" in insn.op_str:
            parts = [p.strip() for p in insn.op_str.split(",")]
            if len(parts) == 3 and parts[1] in last_adrp:
                off = int(parts[2].lstrip("#"), 16)
                addr = last_adrp[parts[1]] + off
                if 0x74A800 <= addr < len(rodata):
                    end = rodata.find(b"\x00", addr, addr + 120)
                    if end != -1:
                        s = rodata[addr:end]
                        try:
                            note = f' ; "{s.decode("utf-8")}"'
                        except Exception:
                            note = f" ; bytes={s[:24].hex()}"
        print(f"0x{insn.address:08x}: {insn.mnemonic:8s} {insn.op_str}{note}")


if __name__ == "__main__":
    so = sys.argv[1]
    s = int(sys.argv[2], 16)
    e = int(sys.argv[3], 16)
    disasm_range(so, s, e)
