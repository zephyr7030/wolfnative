#!/usr/bin/env python3
"""
lift64_cpu.py - mechanical x86-64 -> C static recompiler, CPU-struct model.

The 64-bit sibling of lift32_cpu.py. Emits `void L_<addr>(CPU *c)` against
runtime/recomp64_cpu/cpu64.h, one C statement per instruction, with calls and
returns modelled on the emulated stack exactly as the hardware does them.

Why this is a separate module and not a mode flag on lift32_cpu
---------------------------------------------------------------
Three differences run through every operand, so a flag would have to be
consulted in every method and a missed one fails silently:

  1. A 32-bit register write ZERO-EXTENDS to 64 bits. `mov eax, 1` clears
     RAX's high half; `mov ax, 1` does not clear anything above bit 15. This is
     the most common instruction in a 64-bit binary (1.3M of 3.6M measured on
     Star Wars Battle Pods), so it is not an edge case to bolt on. Miss it and
     a stale high half folds into the next address computation, giving a
     pointer wrong by some multiple of 4 GB - an access violation a long way
     from the instruction that caused it.
  2. RIP-relative addressing. x86-64 reaches its own globals as a signed
     displacement from the NEXT instruction, so an address is not in the
     instruction at all; it has to be reconstructed. 202,114 operands in the
     measured binary. lift32 has no notion of it.
  3. Sixteen GPRs and sixteen XMM registers, with new 8-bit encodings
     (spl/bpl/sil/dil) that alias what are AH/CH/DH/BH without a REX prefix.

Shared with lift32_cpu, by import rather than by copy: the SSE tables, the
string-op set and the TODO formatter. The SSE *semantics* are identical between
modes and having two copies drift apart is the failure this avoids.

What is deliberately not translated
-----------------------------------
x87 and MMX. The Win64 ABI puts every float in XMM; a shipping UE3 build
measures 421 x87 and 4 MMX instructions in 3.6M, essentially all inside data
that the disassembler walked into. These emit RECOMP_TODO, which names the
address and mnemonic, rather than a plausible-looking wrong answer.

Usage:
  py -3.11 lift64_cpu.py <pe-file> <funcs.txt> <out.c> [0xADDR ...]

funcs.txt lines: "0xADDR  size  name" (an IDA/Ghidra export).
"""
import sys
import re

from capstone import Cs, CS_ARCH_X86, CS_MODE_64
from capstone.x86 import (
    X86_OP_REG, X86_OP_IMM, X86_OP_MEM, X86_REG_RIP,
)

# One source of truth for the SSE semantics and the TODO shape. These tables are
# mode-independent: a `mulss` means the same thing in both.
from lift32_cpu import (
    SSE_ARITH, SSE_BITWISE, SSE_CMP_PRED, SSE_CMP_RE, SSE_MOV128,
    SSE_AMBIGUOUS, SSE_MNEMONICS, STRING_OPS, REP_PREFIXES, _todo,
)

IMAGE_BASE = 0x140000000     # overridden from the PE's ImageBase in main()

# The string operations, plus the quadword forms that only exist in long mode.
#
# STRING_OPS comes from lift32_cpu and stops at the doubleword, because a
# 32-bit target has no MOVSQ. Inheriting that set unchanged left movsq, stosq,
# lodsq, scasq and cmpsq falling through to a RECOMP_TODO - and `rep movsq` is
# how a 64-bit compiler inlines a structure copy, so the gap sits directly in
# the path of anything that copies memory. It aborted Battle Pods inside the
# package loader the moment the packages actually started loading.
STRING_OPS64 = STRING_OPS | frozenset((
    'movsq', 'stosq', 'lodsq', 'scasq', 'cmpsq',
))


# ---- register tables -------------------------------------------------------
#
# Built rather than written out: sixteen registers times five widths is eighty
# names, and a hand-written table of eighty is a table with a typo in it.

_LOW8 = ['ax', 'cx', 'dx', 'bx', 'sp', 'bp', 'si', 'di']

R64 = {}        # name -> itself
R32 = {}        # name -> 64-bit parent
R16 = {}
R8L = {}
R8H = {'ah': 'rax', 'ch': 'rcx', 'dh': 'rdx', 'bh': 'rbx'}

for _i, _n in enumerate(_LOW8):
    _q = 'r' + _n                      # rax rcx rdx rbx rsp rbp rsi rdi
    R64[_q] = _q
    R32['e' + _n] = _q                 # eax ...
    R16[_n] = _q                       # ax ...
    # al/cl/dl/bl for the first four; spl/bpl/sil/dil for the rest. The latter
    # are REX-only encodings that occupy the slots AH/CH/DH/BH use without REX.
    R8L[('a', 'c', 'd', 'b')[_i] + 'l' if _i < 4 else _n + 'l'] = _q

for _i in range(8, 16):
    _q = 'r%d' % _i
    R64[_q] = _q
    R32[_q + 'd'] = _q
    R16[_q + 'w'] = _q
    R8L[_q + 'b'] = _q

# Segment registers. In long mode only GS has a base that addresses anything
# (the TEB); the rest are stored for completeness and take no part in an
# address. Anything that actually reads one is caught as a TODO rather than
# lifted into a flat access that is quietly wrong.
SEG = {'cs', 'ds', 'es', 'fs', 'gs', 'ss'}

ALL_REGS = {}
for _t, _w in ((R64, 8), (R32, 4), (R16, 2), (R8L, 1), (R8H, 1)):
    for _k in _t:
        ALL_REGS[_k] = _w


def reg_parent(name):
    for t in (R64, R32, R16, R8L, R8H):
        if name in t:
            return t[name]
    return None


def reg_read(name):
    """The C expression for a register's current value, at its own width."""
    if name in R64:
        return 'c->%s' % name
    if name in R32:
        return 'R32(c->%s)' % R32[name]
    if name in R16:
        return 'R16(c->%s)' % R16[name]
    if name in R8L:
        return 'R8L(c->%s)' % R8L[name]
    if name in R8H:
        return 'R8H(c->%s)' % R8H[name]
    raise NotImplementedError('reg_read %s' % name)


def reg_write(name, val):
    """The C statement that writes a register.

    SET32 is the one that matters - see the header. Everything else preserves
    the bits above its own width, exactly as the hardware does.
    """
    if name in R64:
        return 'SET64(c->%s, %s);' % (name, val)
    if name in R32:
        return 'SET32(c->%s, %s);' % (R32[name], val)      # zero-extends
    if name in R16:
        return 'SET16(c->%s, %s);' % (R16[name], val)
    if name in R8L:
        return 'SET8L(c->%s, %s);' % (R8L[name], val)
    if name in R8H:
        return 'SET8H(c->%s, %s);' % (R8H[name], val)
    raise NotImplementedError('reg_write %s' % name)


def reg_size(name):
    return ALL_REGS.get(name, 8)


# Packed SSE. lift32_cpu deliberately omits these - on a 32-bit target they are
# rare enough that a TODO beats a guess. On x86-64 they are not rare: the
# measured binary has 10,086 mulps, 9,986 shufps and 6,632 addps, because the
# compiler vectorises the vector maths that a 32-bit build left on the x87
# stack. Omitting them here would TODO out most of the engine's transform code.
PACKED_ARITH = {
    'addps': ('+', 'f32', 4), 'subps': ('-', 'f32', 4),
    'mulps': ('*', 'f32', 4), 'divps': ('/', 'f32', 4),
    'addpd': ('+', 'f64', 2), 'subpd': ('-', 'f64', 2),
    'mulpd': ('*', 'f64', 2), 'divpd': ('/', 'f64', 2),
}

PACKED_MINMAX = {
    'minps': ('sse_minf', 'f32', 4), 'maxps': ('sse_maxf', 'f32', 4),
    'minpd': ('sse_mind', 'f64', 2), 'maxpd': ('sse_maxd', 'f64', 2),
}

# cmpps/cmppd write an all-ones or all-zeros mask per lane, for a branchless
# select. Capstone spells the predicate into the mnemonic, as it does for the
# scalar forms.
PACKED_CMP_RE = re.compile(r'^cmp(%s)(ps|pd)$' % '|'.join(SSE_CMP_PRED))

SSE64_EXTRA = (
    frozenset(PACKED_ARITH) | frozenset(PACKED_MINMAX)
    | frozenset({'shufps', 'shufpd', 'unpcklps', 'unpckhps',
                 'unpcklpd', 'unpckhpd', 'movhlps', 'movlhps',
                 'movmskps', 'movmskpd', 'sqrtps', 'sqrtpd', 'rcpps',
                 'rsqrtps', 'rsqrtss', 'rcpss', 'cvtdq2pd',
                 'movlps', 'movhps', 'movlpd', 'movhpd',
                 'cvtsi2ssl', 'cvtsi2sdl', 'cvtsi2ssq', 'cvtsi2sdq',
                 'ldmxcsr', 'stmxcsr'})
)

# ---- packed integer ----
#
# The 32-bit lifter has none of these: a Win32 game of that era does its pixel
# and audio conversion in x87 or by hand. A Win64 build has no x87 to fall back
# on, so the compiler emits the pack/unpack/shift family freely, and UE3's
# colour and texture paths are full of it.
#
# All of them are MMX as well as SSE, with mm0-7 and half the width. _xi raises
# on an mm operand, which turns into a per-instruction TODO rather than a
# silently 128-bit translation of 64-bit code.
PUNPCK = {
    'punpcklbw':  ('u8',  8, 0), 'punpckhbw':  ('u8',  8, 8),
    'punpcklwd':  ('u16', 4, 0), 'punpckhwd':  ('u16', 4, 4),
    'punpckldq':  ('u32', 2, 0), 'punpckhdq':  ('u32', 2, 2),
    'punpcklqdq': ('u64', 1, 0), 'punpckhqdq': ('u64', 1, 1),
}

# (source field, destination field, low, high) - the saturation bounds are the
# destination type's, and packuswb is the odd one: signed source, UNSIGNED
# destination, which is what makes it the one used for colour clamping.
PACK = {
    'packsswb': ('i16', 'i8',  8, -0x80, 0x7f),
    'packssdw': ('i32', 'i16', 4, -0x8000, 0x7fff),
    'packuswb': ('i16', 'u8',  8, 0, 0xff),
}

PSHIFT = {
    'psllw': ('u16', 8, 'l'), 'psrlw': ('u16', 8, 'r'), 'psraw': ('i16', 8, 'a'),
    'pslld': ('u32', 4, 'l'), 'psrld': ('u32', 4, 'r'), 'psrad': ('i32', 4, 'a'),
    'psllq': ('u64', 2, 'l'), 'psrlq': ('u64', 2, 'r'),
}

# Lane-wise, wrapping. The unsigned C types wrap the way the hardware does, so
# the signed forms use the unsigned lane and differ only in the compare.
PLANE = {
    'paddb': ('u8', 16, '+'),  'paddw': ('u16', 8, '+'),
    'paddd': ('u32', 4, '+'),  'paddq': ('u64', 2, '+'),
    'psubb': ('u8', 16, '-'),  'psubw': ('u16', 8, '-'),
    'psubd': ('u32', 4, '-'),  'psubq': ('u64', 2, '-'),
}

# (lane, count, signed, add, low, high)
PSAT = {
    'paddsb':  ('i8', 16, 1, 1, -0x80, 0x7f),
    'paddsw':  ('i16', 8, 1, 1, -0x8000, 0x7fff),
    'psubsb':  ('i8', 16, 1, 0, -0x80, 0x7f),
    'psubsw':  ('i16', 8, 1, 0, -0x8000, 0x7fff),
    'paddusb': ('u8', 16, 0, 1, 0, 0xff),
    'paddusw': ('u16', 8, 0, 1, 0, 0xffff),
    'psubusb': ('u8', 16, 0, 0, 0, 0xff),
    'psubusw': ('u16', 8, 0, 0, 0, 0xffff),
}

# A lane compare writes all-ones or zero, not 0/1.
PCMP = {
    'pcmpeqb': ('u8', 16, '=='), 'pcmpeqw': ('u16', 8, '=='),
    'pcmpeqd': ('u32', 4, '=='), 'pcmpeqq': ('u64', 2, '=='),
    'pcmpgtb': ('i8', 16, '>'),  'pcmpgtw': ('i16', 8, '>'),
    'pcmpgtd': ('i32', 4, '>'),
}

PMINMAX = {
    'pminub': ('u8', 16, '<'),  'pmaxub': ('u8', 16, '>'),
    'pminsw': ('i16', 8, '<'),  'pmaxsw': ('i16', 8, '>'),
    'pminsb': ('i8', 16, '<'),  'pmaxsb': ('i8', 16, '>'),
    'pminuw': ('u16', 8, '<'),  'pmaxuw': ('u16', 8, '>'),
    'pminsd': ('i32', 4, '<'),  'pmaxsd': ('i32', 4, '>'),
    'pminud': ('u32', 4, '<'),  'pmaxud': ('u32', 4, '>'),
}

# (lane, count, selector width, base lane) - pshufd picks four dwords across
# the register; the lw/hw forms shuffle one half and copy the other.
PSHUF = {
    'pshufd':  ('u32', 4, 0, 4),
    'pshuflw': ('u16', 4, 0, 8),
    'pshufhw': ('u16', 4, 4, 8),
}

# The 128-bit moves lift32_cpu's SSE_MOV128 does not carry. Identical to their
# ordinary forms here: the non-temporal hint is about a cache this runtime is
# not managing, and lddqu differs from movdqu only across a cache line.
#
# movntps/movntpd/movntdq were here too until the 32-bit line added them; they
# are imported from SSE_MOV128 now rather than declared twice, which is the
# whole reason the tables are shared instead of copied.
SSE64_MOV128 = frozenset({'movntdqa', 'lddqu'})

PINTEGER_MISC = frozenset({
    'pmullw', 'pmulhw', 'pmulhuw', 'pmaddwd', 'pavgb', 'pavgw',
    'pmovmskb', 'pslldq', 'psrldq', 'pextrw', 'pinsrw', 'pshufb', 'pmuludq',
    # x2ios: SSE3 lane shuffles/alternating add-sub and the SSSE3 byte multiply-add
    'addsubps', 'addsubpd', 'movsldup', 'movshdup', 'pmaddubsw',
})

# ---- AVX (VEX-128) -----------------------------------------------------
#
# x2ios: IL2CPP code built with AVX uses the VEX encoding for the same SSE
# operations, plus FMA3. The 256-bit forms (ymm) are still a TODO: the CPU
# struct has no upper halves yet. A VEX-128 arithmetic result zeroes the
# upper half of the destination; the scalar helpers below do the same.
VEX_MOVE = {
    'vmovaps': 'movaps', 'vmovapd': 'movapd', 'vmovups': 'movups', 'vmovupd': 'movupd',
    'vmovdqa': 'movdqa', 'vmovdqu': 'movdqu', 'vmovntdq': 'movntdq', 'vmovntps': 'movntps',
    'vmovsd': 'movsd', 'vmovss': 'movss', 'vmovd': 'movd', 'vmovq': 'movq',
}

VEX_SCALAR = {
    'vaddsd': ('f64', '+'), 'vaddss': ('f32', '+'),
    'vsubsd': ('f64', '-'), 'vsubss': ('f32', '-'),
    'vmulsd': ('f64', '*'), 'vmulss': ('f32', '*'),
    'vdivsd': ('f64', '/'), 'vdivss': ('f32', '/'),
    'vminsd': ('f64', 'min'), 'vminss': ('f32', 'min'),
    'vmaxsd': ('f64', 'max'), 'vmaxss': ('f32', 'max'),
}

VEX_PACKED = {
    'vaddps': ('f32', 4, '+'), 'vaddpd': ('f64', 2, '+'),
    'vsubps': ('f32', 4, '-'), 'vsubpd': ('f64', 2, '-'),
    'vmulps': ('f32', 4, '*'), 'vmulpd': ('f64', 2, '*'),
    'vdivps': ('f32', 4, '/'), 'vdivpd': ('f64', 2, '/'),
    'vminps': ('f32', 4, 'min'), 'vminpd': ('f64', 2, 'min'),
    'vmaxps': ('f32', 4, 'max'), 'vmaxpd': ('f64', 2, 'max'),
}

# three-operand bitwise: value is the C operator, 'n' is and-not
VEX_BITS = {
    'vandps': '+', 'vandpd': '+', 'vpand': '+', 'vpandd': '+', 'vpandq': '+',
    'vandnps': 'n', 'vandnpd': 'n', 'vpandn': 'n',
    'vorps': '|', 'vorpd': '|', 'vpor': '|', 'vpord': '|', 'vporq': '|',
    'vxorps': '^', 'vxorpd': '^', 'vpxor': '^', 'vpxord': '^', 'vpxorq': '^',
}

VEX_CMP = {'vcomisd': 'comisd', 'vucomisd': 'ucomisd',
           'vcomiss': 'comiss', 'vucomiss': 'ucomiss'}

VEX_FMA_RE = re.compile(r'^(vf(n?)m(add|sub))(132|213|231)(ss|sd|ps|pd)$')
# FMA4 (AMD): VFMADDPS dst, src1, src2, src3 -> dst = src1*src2 + src3.
# UnityPlayer.dll really contains these (120 sites), so the host CPU's own
# instruction set is irrelevant; they must be translated like the FMA3 ones.
VEX_FMA4_RE = re.compile(r'^vf(n?)m(add|sub)(ss|sd|ps|pd)$')

# ---- AVX-256 --------------------------------------------------------------
#
# ymm k is (c->xmm[k], c->xmm_hi[k]).  A VEX.256 write stores both halves; a
# VEX.128 write stores the low half and clears the high one (the lifter appends
# that clear in vex()).
VEX256_MOVE = frozenset({'vmovups', 'vmovupd', 'vmovaps', 'vmovapd',
                         'vmovdqu', 'vmovdqa', 'vmovntdq', 'vmovntps',
                         'vmovntpd'})

VEX256_ARITH = {
    'vaddps': ('f32', 4, '+'), 'vsubps': ('f32', 4, '-'),
    'vmulps': ('f32', 4, '*'), 'vdivps': ('f32', 4, '/'),
    'vaddpd': ('f64', 2, '+'), 'vsubpd': ('f64', 2, '-'),
    'vmulpd': ('f64', 2, '*'), 'vdivpd': ('f64', 2, '/'),
    'vaddsubps': ('f32', 4, '+-'), 'vaddsubpd': ('f64', 2, '+-'),
}

VEX256_MINMAX = {
    'vminps': ('f32', 4, 'sse_minf'), 'vmaxps': ('f32', 4, 'sse_maxf'),
    'vminpd': ('f64', 2, 'sse_mind'), 'vmaxpd': ('f64', 2, 'sse_maxd'),
}

VEX256_BITS = {
    'vandps': '&', 'vandpd': '&', 'vandnps': 'andn', 'vandnpd': 'andn',
    'vorps': '|', 'vorpd': '|', 'vxorps': '^', 'vxorpd': '^',
    'vpand': '&', 'vpandn': 'andn', 'vpor': '|', 'vpxor': '^',
}

# Packed-compare predicates as capstone spells them.  Ordered forms compare
# directly; the unordered ones test for NaN.
def ufld_of(fld):
    return 'u' + fld[1:]


# Capstone spells the predicate suffix several ways (_oq quiet ordered, _os
# signalling ordered, _uq/_us unordered, _q for ord), and the same predicate
# can appear with different suffixes, so the suffix is stripped before lookup.
VCMP_BASE = {
    'eq': '==', 'lt': '<', 'nge': '<', 'le': '<=', 'ngt': '<=',
    'gt': '>', 'nle': '>', 'ge': '>=', 'nlt': '>=', 'neq': '!=',
    'false': '0', 'true': '1', 'ord': 'ord', 'unord': 'unord',
}
VCMP_PRED = dict(VCMP_BASE)
for _b in list(VCMP_BASE):
    for _suf in ('_oq', '_os', '_uq', '_us', '_q'):
        VCMP_PRED[_b + _suf] = VCMP_BASE[_b]


def vcmp_pred(name):
    """'gt_oq' -> '>', 'eq_uq' -> '==', ...; None when it is not a predicate."""
    if name in VCMP_PRED:
        return VCMP_PRED[name]
    return VCMP_BASE.get(name.split('_')[0])

# VEX-encoded instructions whose first operand is read, not written: writing
# the upper half clear for them would corrupt the register.
VEX_NO_DEST = frozenset({
    'vcomisd', 'vucomisd', 'vcomiss', 'vucomiss',
    'vmovmskps', 'vmovmskpd', 'vpmovmskb', 'vtestps', 'vtestpd', 'vptest',
    'vmaskmovps', 'vmaskmovpd', 'vpmaskmovd', 'vpmaskmovq',
    'vldmxcsr', 'vstmxcsr', 'vzeroupper', 'vzeroall',
})

# Mnemonics that only exist in the AVX-256 tests above but whose 128-bit forms
# the generic SSE path already handles.
VEX128_EXTRA = frozenset({
    'vpsllvq', 'vpsrlvq', 'vpsllvd', 'vpsrlvd',
    'vblendvps', 'vblendvpd',
    'vcvtsi2sd', 'vcvtsi2ss', 'vcvttsd2si', 'vcvttss2si', 'vcvtsd2si',
    'vcvtss2si', 'vcvtdq2ps', 'vcvttps2dq', 'vcvtps2dq', 'vcvtpd2dq',
    'vcvttpd2dq', 'vcvtps2pd', 'vcvtpd2ps',
    'vroundss', 'vroundsd', 'vroundps', 'vroundpd',
    'vldmxcsr', 'vstmxcsr', 'vpmovmskb', 'vshufps', 'vshufpd',
    'vpmulld', 'vpblendvb', 'vpermilpd', 'vpermpd', 'vpermps',
})


# ---- MMX -----------------------------------------------------------------
#
# x2ios: Unity's own CRT implements strlen/memcmp with MMX (pxor mm0,mm0;
# movq mm1,[rdi]; psadbw mm1,mm0), so these run on the very first string call.
# The host CPU struct carries mm[8] next to xmm[16]; real hardware aliases
# mm0-7 with x87 st(0-7), which this runtime does not model at all, so the
# alias is the one place where the model differs (no code mixes the two here).
MMX_MNEMONICS = frozenset({
    'pshufw', 'movdq2q', 'pmaddubsw', 'palignr', 'pextrw',
    'movq', 'movd', 'emms', 'pxor', 'pand', 'por', 'pandn',
    'paddb', 'paddw', 'paddd', 'paddq', 'psubb', 'psubw', 'psubd', 'psubq',
    'paddsb', 'paddsw', 'paddusb', 'paddusw', 'psubsb', 'psubsw', 'psubusb', 'psubusw',
    'pcmpeqb', 'pcmpeqw', 'pcmpeqd', 'pcmpgtb', 'pcmpgtw', 'pcmpgtd',
    'pminub', 'pmaxub', 'pminsw', 'pmaxsw',
    'punpcklbw', 'punpckhbw', 'punpcklwd', 'punpckhwd', 'punpckldq', 'punpckhdq',
    'packsswb', 'packssdw', 'packuswb',
    'pmullw', 'pmulhw', 'pmulhuw', 'pmaddwd',
    'psllw', 'psrlw', 'psraw', 'pslld', 'psrld', 'psrad', 'psllq', 'psrlq',
    'psadbw',
})

VEX_MNEMONICS = (frozenset(VEX_MOVE) | frozenset(VEX_SCALAR)
                 | frozenset(VEX_PACKED) | frozenset(VEX_BITS) | frozenset(VEX_CMP))


class VexInsn:
    """A VEX instruction rewritten as its SSE equivalent for Lifter.sse()."""
    __slots__ = ('mnemonic', 'operands', 'op_str', 'address', 'size')

    def __init__(self, insn, mnemonic, operands=None):
        self.mnemonic = mnemonic
        self.operands = list(insn.operands) if operands is None else list(operands)
        self.op_str = insn.op_str
        self.address = insn.address
        self.size = insn.size


SSE64_MNEMONICS = (SSE_MNEMONICS | SSE64_EXTRA
                    | frozenset({'mpsadbw', 'aesenc', 'aesenclast',
                                 'aesdec', 'aesdeclast', 'aesimc',
                                 'aeskeygenassist', 'pcmpistri', 'pcmpestri',
                                 'pinsrb', 'pinsrd', 'pinsrq', 'pextrb',
                                 'pextrd', 'pextrq', 'pmulld', 'roundss',
                                 'roundsd', 'pmaddubsw', 'ldmxcsr',
                                 'stmxcsr', 'pclmulqdq', 'ptest', 'pabsw',
                                 'pabsd', 'blendvps', 'blendvpd'})
                   | frozenset(PUNPCK) | frozenset(PACK) | frozenset(PSHIFT)
                   | frozenset(PLANE) | frozenset(PSAT) | frozenset(PCMP)
                   | frozenset(PMINMAX) | frozenset(PSHUF) | PINTEGER_MISC
                   | SSE64_MOV128)


class Lifter:
    def __init__(self, image_size, read_va=None, image_base=None):
        self.image_lo = IMAGE_BASE if image_base is None else image_base
        self.image_hi = self.image_lo + image_size
        self.read_va = read_va            # (va, n) -> bytes
        self.func_start = 0
        self.func_end = 0
        self.jumptables = {}
        self.lea_targets = set()          # rip-relative addresses taken by lea
        self.md = Cs(CS_ARCH_X86, CS_MODE_64)
        self.md.detail = True

    # ---- helpers ----------------------------------------------------------
    def in_image(self, a):
        return self.image_lo <= a < self.image_hi

    def rname(self, reg):
        return self.md.reg_name(reg)

    def areg(self, name):
        """A register used to form an address.

        Always read at full width. An address register in long mode is the
        64-bit one even when the instruction names its 32-bit half - except
        under a 0x67 address-size prefix, where the EA really is computed in 32
        bits and then zero-extended. Capstone reports the half it was given, so
        honour that: R32() on a 32-bit name reproduces the truncation.
        """
        if name in R64:
            return 'c->%s' % name
        return reg_read(name)

    def addr_expr(self, insn, op):
        """The effective address of a memory operand.

        RIP-relative is the case that does not exist in 32-bit code and is
        202k operands here. The displacement is relative to the END of the
        instruction, which is why this needs `insn` and not just `op`: getting
        the anchor wrong by the instruction's own length yields an address that
        is plausible, in-image, and points at the wrong global.
        """
        m = op.mem
        if m.base == X86_REG_RIP:
            target = (insn.address + insn.size + m.disp) & 0xFFFFFFFFFFFFFFFF
            return 'GVA(0x%X)' % target

        terms = []
        if m.base:
            terms.append(self.areg(self.rname(m.base)))
        if m.index:
            terms.append('%s*%d' % (self.areg(self.rname(m.index)), m.scale))
        d = m.disp
        if d or not terms:
            # A bare absolute displacement in long mode is either a real
            # absolute address (rare - it needs a 64-bit moffs form or a
            # 32-bit displacement that happens to be in range) or a small
            # constant offset from a base register. Only the former gets GVA.
            if not terms and self.in_image(d & 0xFFFFFFFFFFFFFFFF):
                terms.append('GVA(0x%X)' % (d & 0xFFFFFFFFFFFFFFFF))
            elif d < 0:
                terms.append('(int64_t)(%d)' % d)
            else:
                terms.append('0x%Xull' % d)
        return '(' + ' + '.join(terms) + ')'

    def seg_name(self, op):
        seg = getattr(op.mem, 'segment', 0)
        return self.rname(seg) if seg else None

    def seg_off(self, insn, op):
        m = op.mem
        terms = []
        if m.base:
            terms.append(self.areg(self.rname(m.base)))
        if m.index:
            terms.append('%s*%d' % (self.areg(self.rname(m.index)), m.scale))
        d = m.disp
        if d or not terms:
            terms.append('0x%Xull' % (d & 0xFFFFFFFFFFFFFFFF))
        return '(' + ' + '.join(terms) + ')'

    def _bad_size(self, insn, op, what):
        return NotImplementedError(
            '%s: %d-byte memory operand at %#x (%s %s)'
            % (what, op.size, insn.address, insn.mnemonic, insn.op_str))

    def rd(self, insn, op):
        sz = op.size
        if self.seg_name(op) == 'gs':      # TEB-relative
            off = self.seg_off(insn, op)
            if sz == 8:
                return 'rd_gs64(%s)' % off
            if sz == 4:
                return 'rd_gs32(%s)' % off
            raise self._bad_size(insn, op, 'rd gs:')
        a = self.addr_expr(insn, op)
        if sz not in (1, 2, 4, 8):
            raise self._bad_size(insn, op, 'rd')
        return {1: 'rd8(%s)', 2: 'rd16(%s)', 4: 'rd32(%s)', 8: 'rd64(%s)'}[sz] % a

    def wr(self, insn, op, val):
        sz = op.size
        if self.seg_name(op) == 'gs':
            off = self.seg_off(insn, op)
            if sz == 8:
                return 'wr_gs64(%s, %s);' % (off, val)
            if sz == 4:
                return 'wr_gs32(%s, (uint32_t)(%s));' % (off, val)
            raise self._bad_size(insn, op, 'wr gs:')
        a = self.addr_expr(insn, op)
        if sz not in (1, 2, 4, 8):
            raise self._bad_size(insn, op, 'wr')
        cast = {1: 'uint8_t', 2: 'uint16_t', 4: 'uint32_t', 8: 'uint64_t'}[sz]
        fn = {1: 'wr8', 2: 'wr16', 4: 'wr32', 8: 'wr64'}[sz]
        return '%s(%s, (%s)(%s));' % (fn, a, cast, val)

    def src(self, insn, op):
        if op.type == X86_OP_REG:
            return reg_read(self.rname(op.reg))
        if op.type == X86_OP_IMM:
            # Capstone hands back a sign-extended value. Mask to the operand's
            # own width so the C literal has the bit pattern the hardware sees;
            # the sign extension that x86-64 really does for a 32-bit immediate
            # into a 64-bit operand is then explicit below.
            sz = op.size
            if sz == 8:
                v = op.imm & 0xFFFFFFFFFFFFFFFF
                # movabs and friends: a 64-bit immediate that lands in the
                # image is an absolute address and must track the load base.
                if self.in_image(v):
                    return 'GVA(0x%X)' % v
                return '0x%Xull' % v
            mask = {1: 0xFF, 2: 0xFFFF, 4: 0xFFFFFFFF}[sz]
            return '0x%Xu' % (op.imm & mask)
        if op.type == X86_OP_MEM:
            return self.rd(insn, op)
        raise NotImplementedError('src type')

    def src_ext(self, insn, op, dstsz):
        """A source operand sign-extended to the destination's width.

        x86-64's 32-bit immediates are sign-extended into 64-bit operands:
        `add rax, -1` encodes 0xFFFFFFFF and means -1, not 4294967295. Reading
        it unsigned adds four billion instead of subtracting one.
        """
        if op.type == X86_OP_IMM and dstsz == 8 and op.size == 4:
            return '(uint64_t)(int64_t)(int32_t)0x%Xu' % (op.imm & 0xFFFFFFFF)
        return self.src(insn, op)

    def dst_write(self, insn, op, val):
        if op.type == X86_OP_REG:
            return reg_write(self.rname(op.reg), val)
        if op.type == X86_OP_MEM:
            return self.wr(insn, op, val)
        raise NotImplementedError('dst type')

    def _read_dst(self, insn, op):
        if op.type == X86_OP_REG:
            return reg_read(self.rname(op.reg))
        if op.type == X86_OP_MEM:
            return self.rd(insn, op)
        raise NotImplementedError('read dst')

    def _target(self, insn, op):
        if op.type == X86_OP_IMM:
            return '0x%Xull' % (op.imm & 0xFFFFFFFFFFFFFFFF)
        if op.type == X86_OP_REG:
            return reg_read(self.rname(op.reg))
        if op.type == X86_OP_MEM:
            return self.rd(insn, op)
        raise NotImplementedError('target')

    def _cond(self, m):
        return {
            'je': 'c->zf', 'jz': 'c->zf', 'jne': '!c->zf', 'jnz': '!c->zf',
            'jbe': '(c->cf || c->zf)', 'jna': '(c->cf || c->zf)',
            'ja': '(!c->cf && !c->zf)', 'jnbe': '(!c->cf && !c->zf)',
            'jb': 'c->cf', 'jc': 'c->cf', 'jnae': 'c->cf',
            'jae': '!c->cf', 'jnb': '!c->cf', 'jnc': '!c->cf',
            'jl': '(c->sf != c->of)', 'jnge': '(c->sf != c->of)',
            'jge': '(c->sf == c->of)', 'jnl': '(c->sf == c->of)',
            'jle': '(c->zf || (c->sf != c->of))', 'jng': '(c->zf || (c->sf != c->of))',
            'jg': '(!c->zf && (c->sf == c->of))', 'jnle': '(!c->zf && (c->sf == c->of))',
            'js': 'c->sf', 'jns': '!c->sf', 'jo': 'c->of', 'jno': '!c->of',
            'jp': 'c->pf', 'jpe': 'c->pf', 'jnp': '!c->pf', 'jpo': '!c->pf',
            'jrcxz': '(c->rcx == 0)', 'jecxz': '(R32(c->rcx) == 0)',
        }.get(m)

    # ---- SSE --------------------------------------------------------------
    def _is_xmm(self, op):
        return op.type == X86_OP_REG and self.rname(op.reg).startswith('xmm')

    def _xi(self, op):
        name = self.rname(op.reg) if op.type == X86_OP_REG else '<mem>'
        if not name.startswith('xmm') or not name[3:].isdigit():
            raise NotImplementedError('not an xmm operand: %s' % name)
        return int(name[3:])

    def is_sse(self, insn):
        m = insn.mnemonic
        if re.match(r'^pmov[sz]x?[bwd][wdq]$', m):
            return True
        if m not in SSE64_MNEMONICS and not SSE_CMP_RE.match(m) \
                and not PACKED_CMP_RE.match(m):
            return False
        if re.match(r'^pmov[sz]x?[bwd][wdq]$', m) or re.match(r'^pmov[sz]xdq$', m):
            return True
        if m in SSE_AMBIGUOUS:
            return any(self._is_xmm(o) for o in insn.operands)
        return True

    def _ss(self, insn, op):
        if self._is_xmm(op):
            return 'c->xmm[%d].f32[0]' % self._xi(op)
        return 'rdss(%s)' % self.addr_expr(insn, op)

    def _sd(self, insn, op):
        if self._is_xmm(op):
            return 'c->xmm[%d].f64[0]' % self._xi(op)
        return 'rdsd(%s)' % self.addr_expr(insn, op)

    def _xm(self, insn, op):
        if self._is_xmm(op):
            return 'c->xmm[%d]' % self._xi(op)
        return 'rdxm(%s)' % self.addr_expr(insn, op)

    # ---- MMX ---------------------------------------------------------------
    def _is_mm(self, op):
        return op.type == X86_OP_REG and self.rname(op.reg).startswith('mm')

    def _mmi(self, op):
        return int(self.rname(op.reg)[2:])

    def is_mmx(self, insn):
        m = insn.mnemonic.split()[-1]
        return m == 'emms' or (m in MMX_MNEMONICS
                               and any(self._is_mm(o) for o in insn.operands))

    def _mm_src(self, insn, op):
        if self._is_mm(op):
            return 'c->mm[%d]' % self._mmi(op)
        if op.type == X86_OP_REG:
            return '(uint64_t)(%s)' % self.src(insn, op)
        return 'rd64(%s)' % self.addr_expr(insn, op)

    def _mmx_move(self, insn, m, d, s):
        if self._is_mm(d):
            k = self._mmi(d)
            if m == 'movd':
                return ['c->mm[%d] = (uint32_t)(%s);' % (k, self._mm_src(insn, s))]
            return ['c->mm[%d] = %s;' % (k, self._mm_src(insn, s))]
        if m == 'movd':
            return [self.dst_write(insn, d, '(uint32_t)c->mm[%d]' % self._mmi(s))]
        return ['wr64(%s, c->mm[%d]);' % (self.addr_expr(insn, d), self._mmi(s))]

    def mmx(self, insn):
        m = insn.mnemonic.split()[-1]
        ops = insn.operands
        if m == 'emms':
            return ['/* emms: the x87 tag word is not modelled */']
        d = ops[0]
        s = ops[1] if len(ops) > 1 else None
        if m == 'emms':
            return ['/* emms: MMX/x87 tag words are not modelled */']
        if m in ('movq', 'movd'):
            return self._mmx_move(insn, m, d, s)

        if m == 'pmaddubsw':
            kk = self._mmi(d)
            ssrc = self._mm_src(insn, s)
            out = ['{ uint64_t _a = c->mm[%d], _s = %s; int32_t _t;' % (kk, ssrc)]
            for i in range(4):
                out.append(' _t = (int32_t)((int8_t *)&_a)[%d] * (int32_t)((uint8_t *)&_s)[%d]'
                           ' + (int32_t)((int8_t *)&_a)[%d] * (int32_t)((uint8_t *)&_s)[%d];'
                           ' ((int16_t *)&c->mm[%d])[%d] = (int16_t)(_t < -32768 ? -32768'
                           ' : _t > 32767 ? 32767 : _t);'
                           % (2 * i, 2 * i, 2 * i + 1, 2 * i + 1, kk, i))
            out.append(' }')
            return [''.join(out)]

        if m == 'palignr':
            # (DEST:SRC) shifted right by imm bytes, low 8 bytes kept.
            kk = self._mmi(d)
            imm = ops[2].imm & 0xFF
            return ['{ uint64_t _d = c->mm[%d], _s = %s; uint8_t _t[16];'
                    ' memcpy(_t, &_s, 8); memcpy(_t + 8, &_d, 8);'
                    ' memcpy(&c->mm[%d], _t + %d, 8); }'
                    % (kk, self._mm_src(insn, s), kk, imm)]

        if m == 'pextrw':
            src = s if self._is_mm(s) else s
            if self._is_mm(src):
                return [self.dst_write(insn, d, '((uint16_t *)&c->mm[%d])[%d]'
                                       % (self._mmi(src), ops[2].imm & 7))]
            k2 = self._xi(src)
            return [self.dst_write(insn, d, 'c->xmm[%d].u16[%d]'
                                   % (k2, ops[2].imm & 7))]

        if m == 'movdq2q':
            return ['c->mm[%d] = c->xmm[%d].u64[0];'
                    % (self._mmi(d), self._xi(s))]

        if m == 'pshufw':
            k = self._mmi(d)
            imm = ops[2].imm & 0xFF
            sel = [(imm >> (2 * i)) & 3 for i in range(4)]
            return ['{ uint64_t _s = %s, _r = 0;'
                    ' ((uint16_t *)&_r)[0] = ((uint16_t *)&_s)[%d];'
                    ' ((uint16_t *)&_r)[1] = ((uint16_t *)&_s)[%d];'
                    ' ((uint16_t *)&_r)[2] = ((uint16_t *)&_s)[%d];'
                    ' ((uint16_t *)&_r)[3] = ((uint16_t *)&_s)[%d];'
                    ' c->mm[%d] = _r; }'
                    % (self._mm_src(insn, s), sel[0], sel[1], sel[2], sel[3], k)]

        k = self._mmi(d)
        src = self._mm_src(insn, s) if (s is not None and s.type != X86_OP_IMM) else '0'
        if m in ('pxor', 'pand', 'por', 'pandn'):
            if m == 'pandn':
                return ['c->mm[%d] = ~c->mm[%d] & %s;' % (k, k, src)]
            op = {'pxor': '^', 'pand': '&', 'por': '|'}[m]
            return ['c->mm[%d] %s= %s;' % (k, op, src)]

        if m in PLANE:
            fld, n, op = PLANE[m]
            n //= 2
            ct = {'u8': 'uint8_t', 'u16': 'uint16_t', 'u32': 'uint32_t', 'u64': 'uint64_t'}[fld]
            out = ['{ uint64_t _d = c->mm[%d], _s = %s;' % (k, src)]
            for i in range(n):
                out.append(' ((%s *)&_d)[%d] = (%s)(((%s *)&_d)[%d] %s ((%s *)&_s)[%d]);'
                           % (ct, i, ct, ct, i, op, ct, i))
            out.append(' c->mm[%d] = _d; }' % k)
            return [''.join(out)]

        if m in PSAT:
            fld, n, _sgn, add, lo, hi = PSAT[m]
            n //= 2
            ct = {'i8': 'int8_t', 'i16': 'int16_t', 'u8': 'uint8_t', 'u16': 'uint16_t'}[fld]
            out = ['{ uint64_t _d = c->mm[%d], _s = %s; int64_t _v;' % (k, src)]
            for i in range(n):
                out.append(' _v = (int64_t)((%s *)&_d)[%d] %s (int64_t)((%s *)&_s)[%d];'
                           ' ((%s *)&_d)[%d] = (%s)(_v < %d ? %d : _v > %d ? %d : _v);'
                           % (ct, i, '+' if add else '-', ct, i, ct, i, ct, lo, lo, hi, hi))
            out.append(' c->mm[%d] = _d; }' % k)
            return [''.join(out)]

        if m in PCMP:
            fld, n, op = PCMP[m]
            n //= 2
            uct = {'u8': 'uint8_t', 'u16': 'uint16_t', 'u32': 'uint32_t', 'u64': 'uint64_t'}[fld.replace('i', 'u')]
            ict = {'i8': 'int8_t', 'i16': 'int16_t', 'i32': 'int32_t', 'i64': 'int64_t'}[fld]
            ones = (1 << (64 // n)) - 1
            out = ['{ uint64_t _d = c->mm[%d], _s = %s;' % (k, src)]
            for i in range(n):
                out.append(' ((%s *)&_d)[%d] = (((%s *)&_d)[%d] %s ((%s *)&_s)[%d])'
                           ' ? UINT64_C(%d) : 0;' % (uct, i, ict, i, op, ict, i, ones))
            out.append(' c->mm[%d] = _d; }' % k)
            return [''.join(out)]

        if m in PMINMAX:
            fld, n, op = PMINMAX[m]
            n //= 2
            ct = {'u8': 'uint8_t', 'u16': 'uint16_t', 'i8': 'int8_t', 'i16': 'int16_t',
                  'u32': 'uint32_t', 'i32': 'int32_t', 'u64': 'uint64_t'}[fld]
            out = ['{ uint64_t _d = c->mm[%d], _s = %s;' % (k, src)]
            for i in range(n):
                out.append(' ((%s *)&_d)[%d] = ((%s *)&_d)[%d] %s ((%s *)&_s)[%d]'
                           ' ? ((%s *)&_d)[%d] : ((%s *)&_s)[%d];'
                           % (ct, i, ct, i, op, ct, i, ct, i, ct, i))
            out.append(' c->mm[%d] = _d; }' % k)
            return [''.join(out)]

        if m in PUNPCK:
            fld, n, base = PUNPCK[m]
            half = n // 2
            if half == 0:
                return [_todo(insn.address, '%s %s' % (m, insn.op_str))]
            ct = {'u8': 'uint8_t', 'u16': 'uint16_t', 'u32': 'uint32_t', 'u64': 'uint64_t'}[fld]
            out = ['{ uint64_t _d = c->mm[%d], _s = %s; uint64_t _r = 0;' % (k, src)]
            for i in range(half):
                out.append(' ((%s *)&_r)[%d] = ((%s *)&_d)[%d];' % (ct, 2 * i, ct, base + i))
                out.append(' ((%s *)&_r)[%d] = ((%s *)&_s)[%d];' % (ct, 2 * i + 1, ct, base + i))
            out.append(' c->mm[%d] = _r; }' % k)
            return [''.join(out)]

        if m in PACK:
            sfld, dfld, n, lo, hi = PACK[m]
            n //= 2
            sct = {'i16': 'int16_t', 'i32': 'int32_t'}[sfld]
            dct = {'i8': 'int8_t', 'i16': 'int16_t', 'u8': 'uint8_t'}[dfld]
            out = ['{ uint64_t _d = c->mm[%d], _s = %s; uint64_t _r = 0; int64_t _v;' % (k, src)]
            for i in range(n):
                out.append(' _v = (int64_t)((%s *)&_d)[%d];'
                           ' ((%s *)&_r)[%d] = (%s)(_v < %d ? %d : _v > %d ? %d : _v);'
                           % (sct, i, dct, i, dct, lo, lo, hi, hi))
                out.append(' _v = (int64_t)((%s *)&_s)[%d];'
                           ' ((%s *)&_r)[%d] = (%s)(_v < %d ? %d : _v > %d ? %d : _v);'
                           % (sct, i, dct, n + i, dct, lo, lo, hi, hi))
            out.append(' c->mm[%d] = _r; }' % k)
            return [''.join(out)]

        if m in PSHIFT and ops[1].type == X86_OP_REG:
            fld, n, kind = PSHIFT[m]
            n //= 2
            bits = int(fld[1:])
            ict = 'int%d_t' % bits
            out = ['{ uint64_t _a = c->mm[%d], _c = %s; uint64_t _n = _c & 0xFF;'
                   % (k, self._mm_src(insn, ops[1]))]
            if n == 1:
                if kind == 'l':
                    out.append(' c->mm[%d] = (_n < 64) ? (_a << _n) : 0;' % k)
                else:
                    out.append(' c->mm[%d] = (_n < 64) ? (_a >> _n) : 0;' % k)
            else:
                out.append(' uint64_t _r = _a;')
                for i in range(n):
                    if kind == 'a':
                        out.append(' ((%s *)&_r)[%d] = (%s)((_n < %d)'
                                   ' ? (((%s)((%s *)&_a)[%d]) >> _n)'
                                   ' : (((%s)((%s *)&_a)[%d]) >> %d));'
                                   % (ict, i, ict, bits, ict, ict, i,
                                      ict, ict, i, bits - 1))
                    elif kind == 'l':
                        out.append(' ((uint%d_t *)&_r)[%d] = (_n < %d)'
                                   ' ? (uint%d_t)(((uint%d_t *)&_a)[%d] << _n) : 0;'
                                   % (bits, i, bits, bits, bits, i))
                    else:
                        out.append(' ((uint%d_t *)&_r)[%d] = (_n < %d)'
                                   ' ? (uint%d_t)(((uint%d_t *)&_a)[%d] >> _n) : 0;'
                                   % (bits, i, bits, bits, bits, i))
                out.append(' c->mm[%d] = _r;' % k)
            out.append(' }')
            return [''.join(out)]

        if m in PSHIFT:
            fld, n, kind = PSHIFT[m]
            n //= 2
            # MMX shifts with an immediate are the common form `psraw mm, imm8`
            cnt = ops[1]
            # fld is 'u16'/'u32'/'u64' for the logical shifts and 'i16'/'i32'
            # for the arithmetic ones (PSHIFT follows the SSE table).
            bits = fld[1:]
            ct = 'uint%s_t' % bits
            ict = 'int%s_t' % bits
            if cnt.type != X86_OP_IMM:
                return [_todo(insn.address, '%s %s (variable count)' % (m, insn.op_str))]
            sh = cnt.imm & 0xFF
            width = int(bits)
            out = ['{ uint64_t _d = c->mm[%d];' % k]
            for i in range(n):
                if kind == 'a':
                    k2 = min(sh, width - 1)
                    out.append(' ((%s *)&_d)[%d] = (%s)(((%s *)&_d)[%d] >> %d);'
                               % (ct, i, ct, ict, i, k2))
                else:
                    expr = '0' if sh >= width else '((%s *)&_d)[%d] %s %d'
                    if sh >= width:
                        out.append(' ((%s *)&_d)[%d] = 0;' % (ct, i))
                    else:
                        out.append(' ((%s *)&_d)[%d] = (%s)(((%s *)&_d)[%d] %s %d);'
                                   % (ct, i, ct, ct, i, '<<' if kind == 'l' else '>>', sh))
            out.append(' c->mm[%d] = _d; }' % k)
            return [''.join(out)]

        if m in ('pmullw', 'pmulhw', 'pmulhuw'):
            unsigned = m == 'pmulhuw'
            fld = 'u16' if unsigned else 'i16'
            ct = 'uint16_t' if unsigned else 'int16_t'
            wide = 'uint32_t' if unsigned else 'int32_t'
            shift = 0 if m == 'pmullw' else 16
            out = ['{ uint64_t _d = c->mm[%d], _s = %s;' % (k, src)]
            for i in range(4):
                out.append(' ((uint16_t *)&_d)[%d] = (uint16_t)(((%s)((%s *)&_d)[%d] *'
                           ' (%s)((%s *)&_s)[%d]) >> %d);'
                           % (i, wide, ct, i, wide, ct, i, shift))
            out.append(' c->mm[%d] = _d; }' % k)
            return [''.join(out)]

        if m == 'pmaddwd':
            out = ['{ uint64_t _d = c->mm[%d], _s = %s;' % (k, src)]
            for i in range(2):
                out.append(' ((int32_t *)&_d)[%d] = (int32_t)((int32_t)((int16_t *)&_d)[%d]'
                           ' * (int32_t)((int16_t *)&_s)[%d] + (int32_t)((int16_t *)&_d)[%d]'
                           ' * (int32_t)((int16_t *)&_s)[%d]);'
                           % (i, 2 * i, 2 * i, 2 * i + 1, 2 * i + 1))
            out.append(' c->mm[%d] = _d; }' % k)
            return [''.join(out)]

        if m == 'psadbw':
            out = ['{ uint64_t _d = c->mm[%d], _s = %s; uint64_t _t = 0; int _i;' % (k, src)]
            out.append(' for (_i = 0; _i < 8; _i++) _t += (uint64_t)'
                       '(((uint8_t *)&_d)[_i] > ((uint8_t *)&_s)[_i]'
                       ' ? ((uint8_t *)&_d)[_i] - ((uint8_t *)&_s)[_i]'
                       ' : ((uint8_t *)&_s)[_i] - ((uint8_t *)&_d)[_i]);')
            out.append(' c->mm[%d] = _t; }' % k)
            return [''.join(out)]

        return [_todo(insn.address, '%s %s (mmx not modelled)' % (m, insn.op_str))]

    # ---- AVX (VEX) --------------------------------------------------------
    def is_vex(self, insn):
        m = insn.mnemonic
        if m in VEX_MNEMONICS or m in ('vzeroupper', 'vzeroall'):
            return True
        if VEX_FMA_RE.match(m) is not None or VEX_FMA4_RE.match(m) is not None:
            return True
        if m.startswith('vp') and (m[1:] in PLANE or m[1:] in PSHIFT or m[1:] in PCMP):
            return True
        if m in ('vpmovmskb', 'vmovmskps', 'vmovmskpd',
                 'vpshufd', 'vcvtdq2pd', 'vcvtsd2ss', 'vcvtss2sd'):
            return True
        if m in VEX128_EXTRA:
            return True
        if re.match(r'^vpmov[sz]x?[bwd][wdq]$', m):
            return True
        # Anything else VEX-encoded on an xmm/ymm operand goes to vex(), so an
        # unknown instruction fails there with its own mnemonic instead of
        # falling through to the integer decoder.
        if m.startswith('v'):
            for o in insn.operands:
                if o.type == X86_OP_REG:
                    n = self.rname(o.reg)
                    if n.startswith('xmm') or n.startswith('ymm'):
                        return True
        return False

    def _vex_elem(self, insn, op, fld):
        if self._is_xmm(op):
            return 'c->xmm[%d].%s[0]' % (self._xi(op), fld)
        return '%s(%s)' % ('rdsd' if fld == 'f64' else 'rdss', self.addr_expr(insn, op))

    def _vex_move(self, insn, m):
        ops = insn.operands
        if m in ('movsd', 'movss') and len(ops) == 3:
            # VEX.NDS merge form: low lane from ops[2], everything else from ops[1]
            d, a, b = ops
            k = self._xi(d)
            fld = 'u64' if m == 'movsd' else 'u32'
            return ['{ XMM _a = %s, _b = %s; c->xmm[%d] = _a; c->xmm[%d].%s[0] = _b.%s[0]; }'
                    % (self._xm(insn, a), self._xm(insn, b), k, k, fld, fld)]
        out = self.sse(VexInsn(insn, m))
        if (m in ('movsd', 'movss') and len(ops) == 2
                and self._is_xmm(ops[0]) and self._is_xmm(ops[1])):
            # VEX reg-reg copy zeroes the upper half, unlike SSE's merge
            out.append('c->xmm[%d].u64[1] = 0;' % self._xi(ops[0]))
        return out

    def vex(self, insn):
        out = self._vex(insn)
        # A VEX.128 write clears the destination's upper 128 bits; a legacy
        # SSE write leaves them alone.  Modelling that is what lets 256-bit
        # code mix widths on one register.
        if (not self._is_256(insn) and insn.operands
                and insn.mnemonic not in VEX_NO_DEST):
            d = insn.operands[0]
            if self._is_xmm(d):
                k = self._xi(d)
                out = list(out)
                out.append('c->xmm_hi[%d].u64[0] = c->xmm_hi[%d].u64[1] = 0;' % (k, k))
        return out

    def _vex(self, insn):
        m, ops, ea = insn.mnemonic, insn.operands, insn.address
        d = ops[0] if ops else None
        if m in ('vzeroupper', 'vzeroall'):
            # vzeroupper zeroes bits 255:128 of every ymm; vzeroall also
            # clears the low halves.  Indexed stores (not memset on the array
            # name) so the localize pass sees them as register writes.
            out = ['{ int _i;']
            if m == 'vzeroall':
                out.append(' for (_i = 0; _i < 16; _i++)'
                           ' c->xmm[_i].u64[0] = c->xmm[_i].u64[1] = 0;')
            out.append(' for (_i = 0; _i < 16; _i++)'
                       ' c->xmm_hi[_i].u64[0] = c->xmm_hi[_i].u64[1] = 0; }')
            return [''.join(out)]
        if self._is_256(insn):
            return self._vex256(insn)
        if m in VEX_CMP:
            return self.sse(VexInsn(insn, VEX_CMP[m]))
        if m in VEX_MOVE:
            return self._vex_move(insn, VEX_MOVE[m])

        if m in VEX_SCALAR:
            fld, op = VEX_SCALAR[m]
            d, a, b = ops
            k = self._xi(d)
            v = self._vex_elem(insn, b, fld)
            if op in ('min', 'max'):
                test = '<' if op == 'min' else '>'
                val = '(_a.%s[0] %s %s ? _a.%s[0] : %s)' % (fld, test, v, fld, v)
            else:
                val = '_a.%s[0] %s %s' % (fld, op, v)
            return ['{ XMM _a = %s; c->xmm[%d].%s[0] = %s; c->xmm[%d].u64[1] = 0; }'
                    % (self._xm(insn, a), k, fld, val, k)]

        if m in VEX_PACKED:
            fld, n, op = VEX_PACKED[m]
            d, a, b = ops
            k = self._xi(d)
            out = ['{ XMM _a = %s, _b = %s;' % (self._xm(insn, a), self._xm(insn, b))]
            for i in range(n):
                if op in ('min', 'max'):
                    t = '<' if op == 'min' else '>'
                    out.append(' c->xmm[%d].%s[%d] = _a.%s[%d] %s _b.%s[%d] ? _a.%s[%d] : _b.%s[%d];'
                               % (k, fld, i, fld, i, t, fld, i, fld, i, fld, i))
                else:
                    out.append(' c->xmm[%d].%s[%d] = _a.%s[%d] %s _b.%s[%d];'
                               % (k, fld, i, fld, i, op, fld, i))
            out.append(' }')
            return [''.join(out)]

        if m in VEX_BITS:
            kind = VEX_BITS[m]
            d, a, b = ops
            k = self._xi(d)
            if kind == 'n':
                lanes = ('c->xmm[%d].u64[0] = ~_a.u64[0] & _b.u64[0];'
                         ' c->xmm[%d].u64[1] = ~_a.u64[1] & _b.u64[1];' % (k, k))
            else:
                lanes = ('c->xmm[%d].u64[0] = _a.u64[0] %s _b.u64[0];'
                         ' c->xmm[%d].u64[1] = _a.u64[1] %s _b.u64[1];'
                         % (k, kind, k, kind))
            return ['{ XMM _a = %s, _b = %s; %s }'
                    % (self._xm(insn, a), self._xm(insn, b), lanes)]

        if m.startswith('vp') and m[1:] in PLANE:
            fld, n, op = PLANE[m[1:]]
            d, a, b = ops
            k = self._xi(d)
            out = ['{ XMM _a = %s, _b = %s;' % (self._xm(insn, a), self._xm(insn, b))]
            for i in range(n):
                out.append(' c->xmm[%d].%s[%d] = _a.%s[%d] %s _b.%s[%d];'
                           % (k, fld, i, fld, i, op, fld, i))
            out.append(' }')
            return [''.join(out)]

        if m.startswith('vp') and m[1:] in PSHIFT:
            fld, n, kind = PSHIFT[m[1:]]
            d, a, cnt = ops
            k = self._xi(d)
            if cnt.type != X86_OP_IMM:
                return [_todo(ea, '%s %s (variable shift)' % (m, insn.op_str))]
            sh = cnt.imm & 0xFF
            width = int(fld[1:])
            if kind == 'a':
                sh = min(sh, width - 1)
                fmt = ' c->xmm[%d].%s[%d] = (%s)(_a.%s[%d] >> %d);'
                cast = ('int%d_t' % width)
            elif kind == 'l':
                fmt = ' c->xmm[%d].%s[%d] = 0;' if sh >= width else ' c->xmm[%d].%s[%d] = _a.%s[%d] << %d;'
                cast = None
            else:
                fmt = ' c->xmm[%d].%s[%d] = 0;' if sh >= width else ' c->xmm[%d].%s[%d] = _a.%s[%d] >> %d;'
                cast = None
            out = ['{ XMM _a = %s;' % self._xm(insn, a)]
            for i in range(n):
                if sh >= width and kind != 'a':
                    out.append(fmt % (k, fld, i))
                elif kind == 'a':
                    out.append(fmt % (k, fld, i, cast, fld, i, sh))
                else:
                    out.append(fmt % (k, fld, i, fld, i, sh))
            out.append(' }')
            return [''.join(out)]

        if m.startswith('vp') and m[1:] in PCMP:
            fld, n, op = PCMP[m[1:]]
            d, a, b = ops
            k = self._xi(d)
            ufld = 'u' + fld[1:]
            ones = (1 << (128 // n)) - 1
            out = ['{ XMM _a = %s, _b = %s;' % (self._xm(insn, a), self._xm(insn, b))]
            for i in range(n):
                out.append(' c->xmm[%d].%s[%d] = (_a.%s[%d] %s _b.%s[%d]) ? UINT64_C(%d) : 0;'
                           % (k, ufld, i, fld, i, op, fld, i, ones))
            out.append(' }')
            return [''.join(out)]

        if m in ('vpmovmskb', 'vmovmskps', 'vmovmskpd'):
            return self.sse(VexInsn(insn, m[1:]))

        if m == 'vpshufd':
            k = self._xi(d)
            imm = ops[2].imm & 0xFF
            sel = [(imm >> (2 * i)) & 3 for i in range(4)]
            out = ['{ XMM _s = %s;' % self._xm(insn, ops[1])]
            for i in range(4):
                out.append(' c->xmm[%d].u32[%d] = _s.u32[%d];' % (k, i, sel[i]))
            out.append(' }')
            return [''.join(out)]

        if m in ('vcvtdq2pd', 'vcvtsd2ss', 'vcvtss2sd'):
            out = self.sse(VexInsn(insn, m[1:]))
            out.append('c->xmm[%d].u64[1] = 0;' % self._xi(ops[0]))
            return out

        # ---- remaining AVX-128 forms ---------------------------------
        if m == 'vpshufb':
            return self._vex_pshufb(insn)

        mm = re.match(r'^vpmov([sz])x?([bwd])([wdq])$', m)
        if mm:
            esz = {'b': 1, 'w': 2, 'd': 4}[mm.group(2)]
            dsz = {'w': 2, 'd': 4, 'q': 8}[mm.group(3)]
            return self._vex_pmov(insn, mm.group(1) == 's', esz, dsz)

        if m in ('vpunpcklbw', 'vpunpckhbw', 'vpunpcklwd', 'vpunpckhwd',
                 'vpunpckldq', 'vpunpckhdq', 'vpunpcklqdq', 'vpunpckhqdq'):
            fld, n, _base = PUNPCK[m[1:]]
            return self._vex_unpck(insn, fld, n, m[1:][6] == 'h')

        if m in ('vunpcklpd', 'vunpckhpd'):
            return self._vex_unpck(insn, 'f64', 1, m[7] == 'h')

        if m in ('vsqrtss', 'vsqrtsd'):
            fld = 'f32' if m == 'vsqrtss' else 'f64'
            k = self._xi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', False)
            b = self._src2(insn, ops[2], pre, '_b', False)
            return ['{ ' + ' '.join(pre) + ' c->xmm[%d] = %s;'
                    ' c->xmm[%d].%s[0] = sqrt%s(%s.%s[0]); }'
                    % (k, a[0], k, fld, '' if fld == 'f64' else 'f', b[0], fld)]

        mm = re.match(r'^vcmp(\w+)(ss|sd)$', m)
        if mm and vcmp_pred(mm.group(1)) is not None:
            pred = vcmp_pred(mm.group(1))
            fld = 'f32' if mm.group(2) == 'ss' else 'f64'
            ufld = 'u32' if fld == 'f32' else 'u64'
            ones = '0xFFFFFFFFu' if fld == 'f32' else 'UINT64_C(0xFFFFFFFFFFFFFFFF)'
            k = self._xi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', False)
            b = self._src2(insn, ops[2], pre, '_b', False)
            cond = '(%s.%s[0] %s %s.%s[0])' % (a[0], fld, pred, b[0], fld)
            return ['{ ' + ' '.join(pre) + ' uint64_t _r = %s ? %s : 0;'
                    ' c->xmm[%d] = %s; c->xmm[%d].%s[0] = _r; }'
                    % (cond, ones, k, a[0], k, ufld)]

        if m == 'vpmulld':
            return self._vex_pint(insn, 'u32', 4, '*')

        if m in ('vblendvps', 'vblendvpd'):
            fld = 'f32' if m == 'vblendvps' else 'f64'
            ln = 4 if fld == 'f32' else 2
            k = self._xi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', False)
            b = self._src2(insn, ops[2], pre, '_b', False)
            msk = self._src2(insn, ops[3], pre, '_m', False)
            sh = 31 if fld == 'f32' else 63
            mfld = 'u32' if fld == 'f32' else 'u64'
            body = []
            for i in range(ln):
                body.append(' c->xmm[%d].%s[%d] = (%s.%s[%d] >> %d) ? %s.%s[%d] : %s.%s[%d];'
                            % (k, fld, i, msk[0], mfld, i, sh,
                               b[0], fld, i, a[0], fld, i))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vpsllvq', 'vpsrlvq', 'vpsllvd', 'vpsrlvd'):
            esz = 8 if m.endswith('q') else 4
            fld = 'u64' if esz == 8 else 'u32'
            bits = esz * 8
            ln = 2 if esz == 8 else 4
            k = self._xi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', False)
            b = self._src2(insn, ops[2], pre, '_b', False)
            shr = 'r' in m[3:6]
            body = []
            for i in range(ln):
                body.append(' c->xmm[%d].%s[%d] = (%s.%s[%d] >= %d) ? 0'
                            ' : %s.%s[%d] %s %s.%s[%d];'
                            % (k, fld, i, b[0], fld, i, bits, a[0], fld, i,
                               '>>' if shr else '<<', b[0], fld, i))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vpslldq', 'vpsrldq'):
            k = self._xi(d)
            sh = ops[2].imm & 0xFF
            src = self._xm(insn, ops[1])
            if sh >= 16:
                return ['memset(&c->xmm[%d], 0, 16);' % k]
            if m == 'vpslldq':
                return ['{ XMM _a = %s; memset(&c->xmm[%d], 0, 16);'
                        ' memcpy(&c->xmm[%d].u8[%d], _a.u8, %d); }'
                        % (src, k, k, sh, 16 - sh)]
            return ['{ XMM _a = %s; memset(&c->xmm[%d], 0, 16);'
                    ' memcpy(&c->xmm[%d].u8, _a.u8 + %d, %d); }'
                    % (src, k, k, sh, 16 - sh)]

        if m in ('vshufps', 'vshufpd') and len(ops) == 4:
            k = self._xi(d)
            imm = ops[3].imm & 0xFF
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', False)
            b = self._src2(insn, ops[2], pre, '_b', False)
            body = []
            if m == 'vshufps':
                sel = [(imm >> (2 * i)) & 3 for i in range(4)]
                body.append(' c->xmm[%d].u32[0] = %s.u32[%d];' % (k, a[0], sel[0]))
                body.append(' c->xmm[%d].u32[1] = %s.u32[%d];' % (k, a[0], sel[1]))
                body.append(' c->xmm[%d].u32[2] = %s.u32[%d];' % (k, b[0], sel[2]))
                body.append(' c->xmm[%d].u32[3] = %s.u32[%d];' % (k, b[0], sel[3]))
            else:
                body.append(' c->xmm[%d].u64[0] = %s.u64[%d];' % (k, a[0], imm & 1))
                body.append(' c->xmm[%d].u64[1] = %s.u64[%d];' % (k, b[0], (imm >> 1) & 1))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vcvtdq2ps', 'vcvtdq2pd', 'vcvttps2dq', 'vcvtps2dq',
                 'vcvtpd2dq', 'vcvttpd2dq', 'vcvtps2pd', 'vcvtpd2ps'):
            k = self._xi(d)
            pre = []
            # vcvtdq2pd/vcvtps2pd read only the low half of a 128-bit source.
            if m in ('vcvtdq2pd', 'vcvtps2pd'):
                a = self._src2(insn, ops[1], pre, '_a', False)
            else:
                a = self._src2(insn, ops[1], pre, '_a', False)
            body = []
            if m == 'vcvtdq2ps':
                for i in range(4):
                    body.append(' c->xmm[%d].f32[%d] = (float)%s.i32[%d];'
                                % (k, i, a[0], i))
            elif m == 'vcvtdq2pd':
                for i in range(2):
                    body.append(' c->xmm[%d].f64[%d] = (double)%s.i32[%d];'
                                % (k, i, a[0], i))
                body.append(' c->xmm[%d].u64[1] = 0;' % k)
            elif m in ('vcvttps2dq', 'vcvtps2dq'):
                rnd = '' if m == 'vcvttps2dq' else 'nearbyint'
                for i in range(4):
                    body.append(' c->xmm[%d].i32[%d] = sse_cvtt_i32(%s((double)%s.f32[%d]));'
                                % (k, i, rnd, a[0], i))
            elif m in ('vcvtpd2dq', 'vcvttpd2dq'):
                rnd = '' if m == 'vcvttpd2dq' else 'nearbyint'
                for i in range(2):
                    body.append(' c->xmm[%d].i32[%d] = sse_cvtt_i32(%s(%s.f64[%d]));'
                                % (k, i, rnd, a[0], i))
                body.append(' c->xmm[%d].u64[1] = 0;' % k)
            elif m == 'vcvtps2pd':
                for i in range(2):
                    body.append(' c->xmm[%d].f64[%d] = (double)%s.f32[%d];'
                                % (k, i, a[0], i))
            else:                       # vcvtpd2ps
                for i in range(2):
                    body.append(' c->xmm[%d].f32[%d] = (float)%s.f64[%d];'
                                % (k, i, a[0], i))
                for i in range(2, 4):
                    body.append(' c->xmm[%d].u32[%d] = 0;' % (k, i))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vcvtsi2sd', 'vcvtsi2ss'):
            k = self._xi(d)
            src = self.src_ext(insn, ops[2], ops[2].size)
            if m == 'vcvtsi2sd':
                val = '(double)(%s)' % src
                fld = 'f64'
            else:
                val = '(float)(%s)' % src
                fld = 'f32'
            return ['{ XMM _d = %s; _d.%s[0] = %s; c->xmm[%d] = _d; }'
                    % (self._xm(insn, ops[1]), fld, val, k)]

        if m in ('vcvttsd2si', 'vcvttss2si', 'vcvtsd2si', 'vcvtss2si'):
            fld = 'f64' if 'sd' in m else 'f32'
            rnd = '' if 'cvtt' in m else 'nearbyint'
            src = self._xm(insn, ops[1])
            if self._is_xmm(d):
                return [_todo(ea, '%s %s (xmm destination)' % (m, insn.op_str))]
            if d.size == 8:
                val = '(uint64_t)sse_cvtt_i64(%s((double)%s.%s[0]))' % (rnd, src, fld)
            else:
                val = '(uint32_t)sse_cvtt_i32(%s((double)%s.%s[0]))' % (rnd, src, fld)
            return [self.dst_write(insn, d, val)]

        if m in ('vroundss', 'vroundsd'):
            k = self._xi(d)
            imm = ops[3].imm & 0xFF
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', False)
            b = self._src2(insn, ops[2], pre, '_b', False)
            mode = ('(unsigned)((c->mxcsr >> 13) & 3)' if imm & 8
                    else str(imm & 3))
            if m == 'vroundss':
                body = (' c->xmm[%d] = %s; c->xmm[%d].f32[0] ='
                        ' (float)x2_round((double)%s.f32[0], %s);'
                        % (k, a[0], k, b[0], mode))
            else:
                body = (' c->xmm[%d] = %s; c->xmm[%d].f64[0] ='
                        ' x2_round(%s.f64[0], %s);' % (k, a[0], k, b[0], mode))
            return ['{ ' + ' '.join(pre) + body + ' }']

        if m == 'vldmxcsr':
            return ['c->mxcsr = rd32(%s);' % self.addr_expr(insn, ops[0])]
        if m == 'vstmxcsr':
            return ['wr32(%s, c->mxcsr);' % self.addr_expr(insn, ops[0])]

        mm = re.match(r'^vperm(ilps|ilpd|q|d|ps|pd)$', m)
        if mm:
            if m.startswith('vpermil'):
                fld = 'f32' if 'ps' in m else 'f64'
                return self._vex_permil(insn, fld, 4 if fld == 'f32' else 2)
            if m == 'vpermq' and ops[2].type == X86_OP_IMM:
                k = self._xi(d)
                imm = ops[2].imm & 0xFF
                sel = [(imm >> (2 * i)) & 3 for i in range(4)]
                src = self._xm(insn, ops[1])
                body = []
                for i in range(4):
                    body.append(' c->xmm[%d].u64[%d] = _a.u64[%d];'
                                % (k, i % 2, sel[i]))
                    if i == 1:
                        body = ['{ XMM _a = %s;' % src] + body
                body.append(' }')
                return [''.join(body)]

        f4 = VEX_FMA4_RE.match(m)
        if f4:
            return self._vex_fma4(insn, f4)

        f = VEX_FMA_RE.match(m)
        if f is None:
            return [_todo(ea, '%s %s' % (m, insn.op_str))]
        return [self._vex_fma(insn, f)]

    def _vex_fma(self, insn, f):
        negate, sub, order, suf = f.group(2) == 'n', f.group(3) == 'sub', f.group(4), f.group(5)
        d, s2, s3 = insn.operands
        k = self._xi(d)
        fld = 'f64' if suf in ('sd', 'pd') else 'f32'
        # FMA3 operand orders: 132 = d*s3 + s2, 213 = s2*d + s3, 231 = s2*s3 + d
        a_op, b_op, c_op = {'132': (d, s3, s2), '213': (s2, d, s3), '231': (s2, s3, d)}[order]
        # load all three sources before any store; d may be one of them
        pre = '{ XMM _a = %s, _b = %s, _c = %s;' % (
            self._xm(insn, a_op), self._xm(insn, b_op), self._xm(insn, c_op))
        fn = 'fma' if fld == 'f64' else 'fmaf'
        ca = '-_a' if negate else '_a'
        cc = '-_c' if sub else '_c'
        if suf in ('sd', 'ss'):
            return (pre + ' c->xmm[%d].%s[0] = %s(%s.%s[0], _b.%s[0], %s.%s[0]);'
                    ' c->xmm[%d].u64[1] = 0; }'
                    % (k, fld, fn, ca, fld, fld, cc, fld, k))
        n = 2 if suf == 'pd' else 4
        body = ''.join(' c->xmm[%d].%s[%d] = %s(%s.%s[%d], _b.%s[%d], %s.%s[%d]);'
                       % (k, fld, i, fn, ca, fld, i, fld, i, cc, fld, i) for i in range(n))
        return pre + body + ' }'

    # ---- x2ios: vector helpers shared by the 128- and 256-bit paths --------
    def _is_ymm(self, op):
        return op.type == X86_OP_REG and self.rname(op.reg).startswith('ymm')

    def _yi(self, op):
        if self._is_ymm(op):
            return int(self.rname(op.reg)[3:])
        return self._xi(op)

    def _is_256(self, insn):
        return any(o.size == 32 for o in insn.operands)

    def _dst2(self, k, wide):
        out = ['c->xmm[%d]' % k]
        if wide:
            out.append('c->xmm_hi[%d]' % k)
        return out

    def _src2(self, insn, op, pre, name, wide):
        """Load a vector source into temps; returns one C name per 128 half.

        Loading first is what makes `vaddps ymm0, ymm0, ymm0` and every other
        in-place form correct: the destination is written only after all
        sources have been read.
        """
        if op.type == X86_OP_REG:
            j = self._yi(op)
            refs = ['c->xmm[%d]' % j]
            if wide:
                refs.append('c->xmm_hi[%d]' % j)
            for i, r in enumerate(refs):
                pre.append('XMM %s%d = %s;' % (name, i, r))
            return ['%s%d' % (name, i) for i in range(len(refs))]
        if wide:
            pre.append('XMM %s0, %s1; rd256(%s, &%s0, &%s1);'
                       % (name, name, self.addr_expr(insn, op), name, name))
            return ['%s0' % name, '%s1' % name]
        pre.append('XMM %s0; rd128(%s, &%s0);' % (name, self.addr_expr(insn, op), name))
        return ['%s0' % name]

    # ---- lane-wise families ----------------------------------------------
    def _vex_lane(self, insn, fld, n, op):
        wide = self._is_256(insn)
        d = insn.operands[0]
        k = self._yi(d)
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        b = self._src2(insn, insn.operands[2], pre, '_b', wide)
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            for i in range(n):
                o = ('+' if i % 2 == 0 else '-') if op == '+-' else op
                body.append(' %s.%s[%d] = %s.%s[%d] %s %s.%s[%d];'
                            % (dst, fld, i, a[h], fld, i, o, b[h], fld, i))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_minmax(self, insn, fld, n, fn):
        wide = self._is_256(insn)
        k = self._yi(insn.operands[0])
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        b = self._src2(insn, insn.operands[2], pre, '_b', wide)
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            for i in range(n):
                body.append(' %s.%s[%d] = %s(%s.%s[%d], %s.%s[%d]);'
                            % (dst, fld, i, fn, a[h], fld, i, b[h], fld, i))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_bits(self, insn, op):
        wide = self._is_256(insn)
        k = self._yi(insn.operands[0])
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        b = self._src2(insn, insn.operands[2], pre, '_b', wide)
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            for i in range(2):
                if op == 'andn':
                    body.append(' %s.u64[%d] = ~%s.u64[%d] & %s.u64[%d];'
                                % (dst, i, a[h], i, b[h], i))
                else:
                    body.append(' %s.u64[%d] = %s.u64[%d] %s %s.u64[%d];'
                                % (dst, i, a[h], i, op, b[h], i))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_pint(self, insn, fld, n, op):
        wide = self._is_256(insn)
        k = self._yi(insn.operands[0])
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        b = self._src2(insn, insn.operands[2], pre, '_b', wide)
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            for i in range(n):
                body.append(' %s.%s[%d] = %s.%s[%d] %s %s.%s[%d];'
                            % (dst, fld, i, a[h], fld, i, op, b[h], fld, i))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_pcmp(self, insn, fld, n, op):
        wide = self._is_256(insn)
        k = self._yi(insn.operands[0])
        ufld = 'u' + fld[1:]
        ones = (1 << (128 // n)) - 1
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        b = self._src2(insn, insn.operands[2], pre, '_b', wide)
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            for i in range(n):
                body.append(' %s.%s[%d] = (%s.%s[%d] %s %s.%s[%d])'
                            ' ? UINT64_C(%d) : 0;'
                            % (dst, ufld, i, a[h], fld, i, op, b[h], fld, i, ones))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_fcmp(self, insn, pred, fld, n):
        wide = self._is_256(insn)
        k = self._yi(insn.operands[0])
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        b = self._src2(insn, insn.operands[2], pre, '_b', wide)
        ufld = 'u32' if fld == 'f32' else 'u64'
        ones = '0xFFFFFFFFu' if fld == 'f32' else 'UINT64_C(0xFFFFFFFFFFFFFFFF)'
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            for i in range(n):
                if pred == 'ord':
                    cond = '(%s.%s[%d] == %s.%s[%d] && %s.%s[%d] == %s.%s[%d])' % (
                        a[h], fld, i, a[h], fld, i, b[h], fld, i, b[h], fld, i)
                elif pred == 'unord':
                    cond = '(%s.%s[%d] != %s.%s[%d] || %s.%s[%d] != %s.%s[%d])' % (
                        a[h], fld, i, a[h], fld, i, b[h], fld, i, b[h], fld, i)
                elif pred in ('0', '1'):
                    cond = pred
                else:
                    cond = '(%s.%s[%d] %s %s.%s[%d])' % (
                        a[h], fld, i, pred, b[h], fld, i)
                body.append(' %s.%s[%d] = %s ? %s : 0;'
                            % (dst, ufld, i, cond, ones))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_pshift(self, insn, fld, n, kind):
        wide = self._is_256(insn)
        k = self._yi(insn.operands[0])
        cnt = insn.operands[2]
        bits = int(fld[1:])
        ict = 'int%d_t' % bits
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        body = []
        if cnt.type == X86_OP_IMM:
            sh = cnt.imm & 0xFF
            for h, dst in enumerate(self._dst2(k, wide)):
                for i in range(n):
                    if kind == 'a':
                        body.append(' %s.%s[%d] = (%s)(%s.%s[%d] >> %d);'
                                    % (dst, fld, i, ict, a[h], fld, i,
                                       min(sh, bits - 1)))
                    elif sh >= bits:
                        body.append(' %s.%s[%d] = 0;' % (dst, fld, i))
                    else:
                        body.append(' %s.%s[%d] = %s.%s[%d] %s %d;'
                                    % (dst, fld, i, a[h], fld, i,
                                       '<<' if kind == 'l' else '>>', sh))
        else:
            # Count vector: one shift count per lane, taken from the low bits.
            b = self._src2(insn, cnt, pre, '_c', wide)
            mask = bits - 1
            for h, dst in enumerate(self._dst2(k, wide)):
                for i in range(n):
                    if kind == 'a':
                        body.append(' %s.%s[%d] = (%s)(%s.%s[%d]'
                                    ' >> ((%s.%s[%d] < %d) ? %s.%s[%d] : %d));'
                                    % (dst, fld, i, ict, a[h], fld, i,
                                       b[h], fld, i, bits, b[h], fld, i, mask))
                    elif kind == 'l':
                        body.append(' %s.%s[%d] = %s.%s[%d]'
                                    ' << ((%s.%s[%d] < %d) ? %s.%s[%d] : %d);'
                                    % (dst, fld, i, a[h], fld, i,
                                       b[h], fld, i, bits, b[h], fld, i, mask))
                    else:
                        body.append(' %s.%s[%d] = (%s.%s[%d] < %d)'
                                    ' ? (%s.%s[%d] >> %s.%s[%d]) : 0;'
                                    % (dst, fld, i, b[h], fld, i, bits,
                                       a[h], ufld_of(fld), i, b[h], fld, i))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_fma3(self, insn, f):
        negate, sub, order, suf = (f.group(2) == 'n', f.group(3) == 'sub',
                                   f.group(4), f.group(5))
        wide = self._is_256(insn)
        d, s2, s3 = insn.operands
        k = self._yi(d)
        fld = 'f64' if suf in ('sd', 'pd') else 'f32'
        n = 2 if fld == 'f64' else 4
        pre = []
        # Operand order 132: d*s3 + s2, 213: s2*d + s3, 231: s2*s3 + d.
        a_op, b_op, c_op = {'132': (d, s3, s2), '213': (s2, d, s3),
                            '231': (s2, s3, d)}[order]
        a = self._src2(insn, a_op, pre, '_a', wide)
        b = self._src2(insn, b_op, pre, '_b', wide)
        c = self._src2(insn, c_op, pre, '_c', wide)
        fn = 'fma' if fld == 'f64' else 'fmaf'
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            if suf in ('sd', 'ss'):
                body.append(' %s.%s[0] = %s(%s%s.%s[0], %s.%s[0], %s%s.%s[0]);'
                            % (dst, fld, fn, '-' if negate else '', a[h], fld,
                               b[h], fld, '-' if sub else '', c[h], fld))
                body.append(' %s.u64[1] = 0;' % dst)
            else:
                for i in range(n):
                    body.append(' %s.%s[%d] = %s(%s%s.%s[%d], %s.%s[%d], %s%s.%s[%d]);'
                                % (dst, fld, i, fn, '-' if negate else '', a[h], fld, i,
                                   b[h], fld, i, '-' if sub else '', c[h], fld, i))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_fma4(self, insn, f):
        negate, sub, suf = (f.group(1) == 'n', f.group(2) == 'sub', f.group(3))
        wide = self._is_256(insn)
        d = insn.operands[0]
        k = self._yi(d)
        fld = 'f64' if suf in ('sd', 'pd') else 'f32'
        n = 2 if fld == 'f64' else 4
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        b = self._src2(insn, insn.operands[2], pre, '_b', wide)
        c = self._src2(insn, insn.operands[3], pre, '_c', wide)
        fn = 'fma' if fld == 'f64' else 'fmaf'
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            if suf in ('sd', 'ss'):
                body.append(' %s.%s[0] = %s(%s%s.%s[0], %s.%s[0], %s%s.%s[0]);'
                            % (dst, fld, fn, '-' if negate else '', a[h], fld,
                               b[h], fld, '-' if sub else '', c[h], fld))
                body.append(' %s.u64[1] = 0;' % dst)
            else:
                for i in range(n):
                    body.append(' %s.%s[%d] = %s(%s%s.%s[%d], %s.%s[%d], %s%s.%s[%d]);'
                                % (dst, fld, i, fn, '-' if negate else '', a[h], fld, i,
                                   b[h], fld, i, '-' if sub else '', c[h], fld, i))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_pmov(self, insn, sign, esz, dsz):
        """pmovzx/pmovsx widening move, 128 or 256 bits of destination."""
        wide = self._is_256(insn)
        d = insn.operands[0]
        s = insn.operands[1]
        k = self._yi(d)
        n = (32 if wide else 16) // dsz
        sct = {'1': ('i8', 'u8'), '2': ('i16', 'u16'), '4': ('i32', 'u32')}[str(esz)]
        if s.type == X86_OP_REG:
            pre = ['XMM _s = c->xmm[%d];' % self._xi(s)]
        else:
            pre = ['XMM _s; memset(&_s, 0, sizeof _s);'
                   ' memcpy(&_s, (void *)(uintptr_t)%s, %d);'
                   % (self.addr_expr(insn, s), n * esz)]
        body = []
        lane = 0
        for h, dst in enumerate(self._dst2(k, wide)):
            for i in range(16 // dsz):
                src = '_s.%s[%d]' % (sct[0] if sign else sct[1], lane)
                lane += 1
                if dsz == 8:
                    body.append(' %s.u64[%d] = (uint64_t)(int64_t)(%s);'
                                % (dst, i, src))
                elif dsz == 4:
                    body.append(' %s.u32[%d] = (uint32_t)(%s);' % (dst, i, src))
                elif dsz == 2:
                    body.append(' %s.u16[%d] = (uint16_t)(%s);' % (dst, i, src))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_unpck(self, insn, fld, n, hi):
        """n = elements taken from each source per 64-bit half (PUNPCK's
        convention), so the 128-bit result holds 2n of them."""
        wide = self._is_256(insn)
        k = self._yi(insn.operands[0])
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        b = self._src2(insn, insn.operands[2], pre, '_b', wide)
        base = n if hi else 0
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            for i in range(n):
                body.append(' %s.%s[%d] = %s.%s[%d];'
                            % (dst, fld, 2 * i, a[h], fld, base + i))
                body.append(' %s.%s[%d] = %s.%s[%d];'
                            % (dst, fld, 2 * i + 1, b[h], fld, base + i))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_permil(self, insn, fld, n):
        """vpermilps/vpermilpd: imm8 form, per 128-bit lane."""
        wide = self._is_256(insn)
        k = self._yi(insn.operands[0])
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        body = []
        imm = insn.operands[2]
        if imm.type == X86_OP_IMM:
            v = imm.imm & 0xFF
            sel = [(v >> (2 * i)) & 3 for i in range(4)] if fld == 'f32' else [(v >> i) & 1 for i in range(4)]
            for h, dst in enumerate(self._dst2(k, wide)):
                for i in range(n):
                    body.append(' %s.%s[%d] = %s.%s[%d];'
                                % (dst, fld, i, a[h], fld, sel[i]))
        else:
            b = self._src2(insn, insn.operands[2], pre, '_b', wide)
            if fld == 'f32':
                idx = lambda h, i: '%s.u32[%d] & 3' % (b[h], i)
            else:
                idx = lambda h, i: '%s.u64[%d] & 1' % (b[h], i)
            for h, dst in enumerate(self._dst2(k, wide)):
                for i in range(n):
                    body.append(' %s.%s[%d] = %s.%s[%s];'
                                % (dst, fld, i, a[h], fld, idx(h, i)))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex_pshufb(self, insn):
        wide = self._is_256(insn)
        k = self._yi(insn.operands[0])
        pre = []
        a = self._src2(insn, insn.operands[1], pre, '_a', wide)
        b = self._src2(insn, insn.operands[2], pre, '_b', wide)
        body = []
        for h, dst in enumerate(self._dst2(k, wide)):
            for j in range(16):
                body.append(' %s.u8[%d] = (%s.u8[%d] & 0x80) ? 0'
                            ' : %s.u8[%s.u8[%d] & 15];'
                            % (dst, j, b[h], j, a[h], b[h], j))
        return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

    def _vex256(self, insn):
        m, ops, ea = insn.mnemonic, insn.operands, insn.address
        d = ops[0]

        # ---- moves and stores ----
        if m in VEX256_MOVE:
            if self._is_ymm(d):
                k = self._yi(d)
                s = ops[1]
                if s.type == X86_OP_REG:
                    j = self._yi(s)
                    return ['c->xmm[%d] = c->xmm[%d]; c->xmm_hi[%d] = c->xmm_hi[%d];'
                            % (k, j, k, j)]
                return ['rd256(%s, &c->xmm[%d], &c->xmm_hi[%d]);'
                        % (self.addr_expr(insn, s), k, k)]
            k = self._yi(ops[1])
            return ['wr256(%s, &c->xmm[%d], &c->xmm_hi[%d]);'
                    % (self.addr_expr(insn, d), k, k)]

        if m in VEX256_ARITH:
            return self._vex_lane(insn, *VEX256_ARITH[m])
        if m in VEX256_MINMAX:
            return self._vex_minmax(insn, *VEX256_MINMAX[m])
        if m in VEX256_BITS:
            return self._vex_bits(insn, VEX256_BITS[m])

        if m.startswith('vp') and m[1:] in PLANE:
            return self._vex_pint(insn, *PLANE[m[1:]])
        if m.startswith('vp') and m[1:] in PCMP:
            return self._vex_pcmp(insn, *PCMP[m[1:]])
        if m.startswith('vp') and m[1:] in PSHIFT:
            return self._vex_pshift(insn, *PSHIFT[m[1:]])
        if m == 'vpmulld':
            return self._vex_pint(insn, 'u32', 4, '*')

        if m in ('vunpcklps', 'vunpckhps', 'vunpcklpd', 'vunpckhpd'):
            fld = 'f32' if m.endswith('ps') else 'f64'
            return self._vex_unpck(insn, fld, 2 if fld == 'f32' else 1,
                                   'h' in m[6:8])

        if m == 'vpshufd':
            k = self._yi(d)
            imm = ops[2].imm & 0xFF
            sel = [(imm >> (2 * i)) & 3 for i in range(4)]
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', True)
            body = []
            for h, dst in enumerate(self._dst2(k, True)):
                for i in range(4):
                    body.append(' %s.u32[%d] = %s.u32[%d];' % (dst, i, a[h], sel[i]))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m == 'vpshufb':
            return self._vex_pshufb(insn)

        if m in ('vpermilps', 'vpermilpd'):
            fld = 'f32' if m.endswith('ps') else 'f64'
            return self._vex_permil(insn, fld, 4 if fld == 'f32' else 2)

        if m == 'vpermq' and ops[2].type == X86_OP_IMM:
            k = self._yi(d)
            imm = ops[2].imm & 0xFF
            sel = [(imm >> (2 * i)) & 3 for i in range(4)]
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', True)
            src = ['%s.u64[0]' % a[0], '%s.u64[1]' % a[0],
                   '%s.u64[0]' % a[1], '%s.u64[1]' % a[1]]
            dst = self._dst2(k, True)
            body = []
            for i in range(4):
                body.append(' %s.u64[%d] = %s;' % (dst[i // 2], i % 2, src[sel[i]]))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vpermd', 'vpermps'):
            k = self._yi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', True)
            b = self._src2(insn, ops[2], pre, '_b', True)
            dst = self._dst2(k, True)
            body = [' uint32_t _s[8], _x[8], _r[8]; int _i;',
                    ' memcpy(_s, &%s, 16); memcpy(_s + 4, &%s, 16);' % (a[0], a[1]),
                    ' memcpy(_x, &%s, 16); memcpy(_x + 4, &%s, 16);' % (b[0], b[1]),
                    ' for (_i = 0; _i < 8; _i++) _r[_i] = _s[_x[_i] & 7];',
                    ' memcpy(&%s, _r, 16); memcpy(&%s, _r + 4, 16);'
                    % (dst[0], dst[1])]
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vpmovmskb', 'vmovmskps', 'vmovmskpd'):
            k = self._yi(ops[1])
            lo = {'vpmovmskb': 'sse_pmovmskb', 'vmovmskps': 'sse_movmskps',
                  'vmovmskpd': 'sse_movmskpd'}[m]
            shift = 16 if m == 'vpmovmskb' else (4 if m == 'vmovmskps' else 2)
            return ['{ XMM _l = c->xmm[%d], _h = c->xmm_hi[%d]; %s }'
                    % (k, k, self.dst_write(
                        insn, d, '((uint32_t)%s(&_l) | ((uint32_t)%s(&_h) << %d))'
                        % (lo, lo, shift)))]

        if m in ('vextractf128', 'vextracti128'):
            k = self._yi(ops[1])
            hi = ops[2].imm & 1
            if self._is_xmm(d):
                j = self._xi(d)
                src = ('c->xmm_hi[%d]' % k) if hi else ('c->xmm[%d]' % k)
                return ['c->xmm[%d] = %s; c->xmm_hi[%d].u64[0] = c->xmm_hi[%d].u64[1] = 0;'
                        % (j, src, j, j)]
            return ['wr128(%s, %s);'
                    % (self.addr_expr(insn, d),
                       ('&c->xmm_hi[%d]' % k) if hi else ('&c->xmm[%d]' % k))]

        if m in ('vinsertf128', 'vinserti128'):
            k = self._yi(d)
            j = self._yi(ops[1])
            hi = ops[3].imm & 1
            s = ops[2]
            load = ('XMM _s = c->xmm[%d];' % self._xi(s) if s.type == X86_OP_REG
                    else 'XMM _s; rd128(%s, &_s);' % self.addr_expr(insn, s))
            put = ('c->xmm_hi[%d] = _s;' % k) if hi else ('c->xmm[%d] = _s;' % k)
            return ['{ %s c->xmm[%d] = c->xmm[%d]; c->xmm_hi[%d] = c->xmm_hi[%d]; %s }'
                    % (load, k, j, k, j, put)]

        if m == 'vbroadcastf128':
            k = self._yi(d)
            return ['{ XMM _t; rd128(%s, &_t); c->xmm[%d] = _t; c->xmm_hi[%d] = _t; }'
                    % (self.addr_expr(insn, ops[1]), k, k)]

        if m in ('vbroadcastss', 'vbroadcastsd'):
            k = self._yi(d)
            fld = 'f32' if m == 'vbroadcastss' else 'f64'
            ln = 4 if fld == 'f32' else 2
            s = ops[1]
            if s.type == X86_OP_REG:
                load = 'double _v = c->xmm[%d].%s[0];' % (self._xi(s), fld)
            else:
                load = ('float _v = rdss(%s);' % self.addr_expr(insn, s)
                        if m == 'vbroadcastss'
                        else 'double _v = rdsd(%s);' % self.addr_expr(insn, s))
            body = [load]
            for h, dst in enumerate(self._dst2(k, True)):
                for i in range(ln):
                    body.append(' %s.%s[%d] = (%s)_v;'
                                % (dst, fld, i, 'float' if fld == 'f32' else 'double'))
            return ['{ ' + ''.join(body) + ' }']

        if m in ('vrcpps', 'vrsqrtps', 'vsqrtps', 'vsqrtpd'):
            fn = {'vrcpps': 'sse_rcp', 'vrsqrtps': 'sse_rsqrt',
                  'vsqrtps': 'sqrtf', 'vsqrtpd': 'sqrt'}[m]
            fld = 'f32' if m != 'vsqrtpd' else 'f64'
            ln = 4 if fld == 'f32' else 2
            k = self._yi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', True)
            body = []
            for h, dst in enumerate(self._dst2(k, True)):
                for i in range(ln):
                    body.append(' %s.%s[%d] = %s(%s.%s[%d]);'
                                % (dst, fld, i, fn, a[h], fld, i))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        mm = re.match(r'^vcmp(\w+)(ps|pd)$', m)
        if mm and vcmp_pred(mm.group(1)) is not None:
            fld = 'f32' if mm.group(2) == 'ps' else 'f64'
            return self._vex_fcmp(insn, vcmp_pred(mm.group(1)), fld,
                                  4 if fld == 'f32' else 2)

        f4 = VEX_FMA4_RE.match(m)
        if f4:
            return self._vex_fma4(insn, f4)
        f3 = VEX_FMA_RE.match(m)
        if f3:
            return self._vex_fma3(insn, f3)

        if m in ('vblendvps', 'vblendvpd'):
            fld = 'f32' if m == 'vblendvps' else 'f64'
            ln = 4 if fld == 'f32' else 2
            k = self._yi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', True)
            b = self._src2(insn, ops[2], pre, '_b', True)
            msk = self._src2(insn, ops[3], pre, '_m', True)
            sh = 31 if fld == 'f32' else 63
            mfld = 'u32' if fld == 'f32' else 'u64'
            body = []
            for h, dst in enumerate(self._dst2(k, True)):
                for i in range(ln):
                    body.append(' %s.%s[%d] = (%s.%s[%d] >> %d) ? %s.%s[%d] : %s.%s[%d];'
                                % (dst, fld, i, msk[h], mfld, i, sh,
                                   b[h], fld, i, a[h], fld, i))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vpmaskmovd', 'vpmaskmovq'):
            esz = 4 if m.endswith('d') else 8
            fld = 'u32' if esz == 4 else 'u64'
            ln = 4 if esz == 4 else 2
            sh = 31 if esz == 4 else 63
            rd, wr = ('rd32', 'wr32') if esz == 4 else ('rd64', 'wr64')
            if d.type == X86_OP_REG:
                k = self._yi(d)
                pre = []
                msk = self._src2(insn, ops[1], pre, '_m', True)
                addr = self.addr_expr(insn, ops[2])
                body = []
                for h, dst in enumerate(self._dst2(k, True)):
                    for i in range(ln):
                        body.append(' %s.%s[%d] = (%s.%s[%d] >> %d) ? %s(%s + %d) : 0;'
                                    % (dst, fld, i, msk[h], fld, i, sh, rd, addr,
                                       h * 16 + i * esz))
                return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']
            k = self._yi(ops[1])
            pre = []
            msk = self._src2(insn, ops[2], pre, '_m', True)
            addr = self.addr_expr(insn, d)
            body = []
            for h in range(2):
                src = ('c->xmm[%d]' % k) if h == 0 else ('c->xmm_hi[%d]' % k)
                for i in range(ln):
                    body.append(' if (%s.%s[%d] >> %d) %s(%s + %d, %s.%s[%d]);'
                                % (msk[h], fld, i, sh, wr, addr, h * 16 + i * esz,
                                   src, fld, i))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vpsllvq', 'vpsrlvq', 'vpsllvd', 'vpsrlvd'):
            esz = 8 if m.endswith('q') else 4
            fld = 'u64' if esz == 8 else 'u32'
            bits = esz * 8
            ln = 2 if esz == 8 else 4
            k = self._yi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', True)
            b = self._src2(insn, ops[2], pre, '_b', True)
            shr = 'r' in m[3:6]
            body = []
            for h, dst in enumerate(self._dst2(k, True)):
                for i in range(ln):
                    body.append(' %s.%s[%d] = (%s.%s[%d] >= %d) ? 0 : %s.%s[%d] %s %s.%s[%d];'
                                % (dst, fld, i, b[h], fld, i, bits, a[h], fld, i,
                                   '>>' if shr else '<<', b[h], fld, i))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vpslldq', 'vpsrldq'):
            k = self._yi(d)
            sh = ops[2].imm & 0xFF
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', True)
            body = []
            for h, dst in enumerate(self._dst2(k, True)):
                if sh >= 16:
                    body.append(' memset(&%s, 0, 16);' % dst)
                elif m == 'vpslldq':
                    body.append(' memset(&%s, 0, 16); memcpy(&%s.u8[%d], %s.u8, %d);'
                                % (dst, dst, sh, a[h], 16 - sh))
                else:
                    body.append(' memset(&%s, 0, 16); memcpy(&%s.u8, %s.u8 + %d, %d);'
                                % (dst, dst, a[h], sh, 16 - sh))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m == 'vcvtdq2ps':
            k = self._yi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', True)
            body = []
            for h, dst in enumerate(self._dst2(k, True)):
                for i in range(4):
                    body.append(' %s.f32[%d] = (float)%s.i32[%d];' % (dst, i, a[h], i))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        if m in ('vcvttps2dq', 'vcvtps2dq'):
            k = self._yi(d)
            pre = []
            a = self._src2(insn, ops[1], pre, '_a', True)
            round_ = '' if m == 'vcvttps2dq' else 'nearbyint'
            body = []
            for h, dst in enumerate(self._dst2(k, True)):
                for i in range(4):
                    body.append(' %s.i32[%d] = sse_cvtt_i32(%s((double)%s.f32[%d]));'
                                % (dst, i, round_, a[h], i))
            return ['{ ' + ' '.join(pre) + ''.join(body) + ' }']

        mm = re.match(r'^vpmov([sz])x?([bwd])([wdq])$', m)
        if mm:
            esz = {'b': 1, 'w': 2, 'd': 4}[mm.group(2)]
            dsz = {'w': 2, 'd': 4, 'q': 8}[mm.group(3)]
            return self._vex_pmov(insn, mm.group(1) == 's', esz, dsz)

        return [_todo(ea, '%s %s (AVX-256 not modelled)' % (m, insn.op_str))]

    def sse(self, insn):
        m = insn.mnemonic
        ops = insn.operands
        d = ops[0]
        s = ops[1] if len(ops) > 1 else None
        ea = insn.address

        # ---- x2ios: SSE4.1 / SSE4.2 / AES-NI ----------------------------
        if m in ('aesdec', 'aesdeclast'):
            k = self._xi(d)
            fn = 'x2_aesdec' if m == 'aesdec' else 'x2_aesdeclast'
            return ['{ XMM _a = c->xmm[%d], _b = %s; %s(&c->xmm[%d], &_a, &_b); }'
                    % (k, self._xm(insn, s), fn, k)]

        if m == 'aesimc':
            k = self._xi(d)
            return ['{ XMM _b = %s; x2_aesimc(&c->xmm[%d], &_b); }'
                    % (self._xm(insn, s), k)]

        if m == 'pclmulqdq':
            k = self._xi(d)
            return ['{ XMM _a = c->xmm[%d], _b = %s;'
                    ' x2_pclmulqdq(&c->xmm[%d], &_a, &_b, %d); }'
                    % (k, self._xm(insn, s), k, ops[2].imm & 0xFF)]

        if m == 'ptest':
            k = self._xi(d)
            return ['{ XMM _a = c->xmm[%d], _b = %s;'
                    ' c->zf = ((_a.u64[0] & _b.u64[0]) == 0 &&'
                    ' (_a.u64[1] & _b.u64[1]) == 0);'
                    ' c->cf = ((_a.u64[0] & ~_b.u64[0]) == 0 &&'
                    ' (_a.u64[1] & ~_b.u64[1]) == 0);'
                    ' c->of = c->sf = c->af = c->pf = 0; }'
                    % (k, self._xm(insn, s))]

        if m == 'pabsw':
            k = self._xi(d)
            out = ['{ XMM _a = c->xmm[%d];' % k]
            for i in range(8):
                out.append(' c->xmm[%d].i16[%d] = (int16_t)(_a.i16[%d] < 0'
                           ' ? -_a.i16[%d] : _a.i16[%d]);' % (k, i, i, i, i))
            out.append(' }')
            return [''.join(out)]

        if m == 'pabsd':
            k = self._xi(d)
            out = ['{ XMM _a = c->xmm[%d];' % k]
            for i in range(4):
                out.append(' c->xmm[%d].i32[%d] = (_a.i32[%d] < 0'
                           ' ? -_a.i32[%d] : _a.i32[%d]);' % (k, i, i, i, i))
            out.append(' }')
            return [''.join(out)]

        if m in ('blendvps', 'blendvpd'):
            fld = 'f32' if m == 'blendvps' else 'f64'
            ln = 4 if fld == 'f32' else 2
            mfld = 'u32' if fld == 'f32' else 'u64'
            sh = 31 if fld == 'f32' else 63
            k = self._xi(d)
            # x2ios: the legacy form has two operands and takes the mask from
            # XMM0 implicitly; capstone reports only dest and source.
            mask = self._xm(insn, ops[2]) if len(ops) > 2 else 'c->xmm[0]'
            out = ['{ XMM _b = %s, _m = %s;'
                   % (self._xm(insn, s), mask)]
            for i in range(ln):
                out.append(' c->xmm[%d].%s[%d] = (_m.%s[%d] >> %d)'
                           ' ? _b.%s[%d] : c->xmm[%d].%s[%d];'
                           % (k, fld, i, mfld, i, sh, fld, i, k, fld, i))
            out.append(' }')
            return [''.join(out)]

        # ---- x2ios: SSE4.1 / SSE4.2 / AES-NI ----------------------------
        if m == 'mpsadbw':
            k = self._xi(d)
            return ['{ XMM _a = c->xmm[%d], _b = %s;'
                    ' x2_mpsadbw(&c->xmm[%d], &_a, &_b, %d); }'
                    % (k, self._xm(insn, s), k, ops[2].imm & 0xFF)]

        if m in ('aesenc', 'aesenclast'):
            k = self._xi(d)
            fn = 'x2_aesenc' if m == 'aesenc' else 'x2_aesenclast'
            return ['{ XMM _a = c->xmm[%d], _b = %s; %s(&c->xmm[%d], &_a, &_b); }'
                    % (k, self._xm(insn, s), fn, k)]

        if m == 'aeskeygenassist':
            k = self._xi(d)
            return ['{ XMM _b = %s; x2_aeskeygenassist(&c->xmm[%d], &_b, %d); }'
                    % (self._xm(insn, s), k, ops[2].imm & 0xFF)]

        if m in ('pcmpistri', 'pcmpestri'):
            k = self._xi(d)
            imm = ops[2].imm & 0xFF
            if ((imm >> 4) & 3) >= 2:
                return [_todo(ea, '%s %s (masked polarity)' % (m, insn.op_str))]
            if m == 'pcmpistri':
                call = 'x2_pcmpistri(c, &c->xmm[%d], &_b, %d)' % (k, imm)
            else:
                call = ('x2_pcmpestri(c, &c->xmm[%d], &_b, %d,'
                        ' (int)(uint32_t)c->rax, (int)(uint32_t)c->rdx)'
                        % (k, imm))
            return ['{ XMM _b = %s; c->rcx = (uint64_t)(uint32_t)%s; }'
                    % (self._xm(insn, s), call)]

        if m in ('pinsrb', 'pinsrd', 'pinsrq'):
            fld = {'pinsrb': 'u8', 'pinsrd': 'u32', 'pinsrq': 'u64'}[m]
            k = self._xi(d)
            return ['{ XMM _d = c->xmm[%d]; _d.%s[%d] = %s; c->xmm[%d] = _d; }'
                    % (k, fld, ops[2].imm & 0xF if m == 'pinsrb' else
                       (ops[2].imm & 3 if m == 'pinsrd' else ops[2].imm & 1),
                       self.src(insn, s), k)]

        if m in ('pextrb', 'pextrd', 'pextrq'):
            fld = {'pextrb': 'u8', 'pextrd': 'u32', 'pextrq': 'u64'}[m]
            k = self._xi(s)
            idx = (ops[2].imm & 0xF if m == 'pextrb' else
                   (ops[2].imm & 3 if m == 'pextrd' else ops[2].imm & 1))
            return [self.dst_write(insn, d, 'c->xmm[%d].%s[%d]' % (k, fld, idx))]

        if m == 'pmulld':
            k = self._xi(d)
            out = ['{ XMM _a = c->xmm[%d], _b = %s;' % (k, self._xm(insn, s))]
            for i in range(4):
                out.append(' c->xmm[%d].u32[%d] = _a.u32[%d] * _b.u32[%d];'
                           % (k, i, i, i))
            out.append(' }')
            return [''.join(out)]

        mm = re.match(r'^pmov([sz])x?([bwd])([wdq])$', m)
        if mm:
            esz = {'b': 1, 'w': 2, 'd': 4}[mm.group(2)]
            dsz = {'b': 1, 'w': 2, 'd': 4, 'q': 8}[mm.group(3)]
            return self._vex_pmov(insn, mm.group(1) == 's', esz, dsz)

        if m in ('roundss', 'roundsd'):
            k = self._xi(d)
            imm = ops[2].imm & 0xFF
            src = self._xm(insn, s)
            mode = ('(unsigned)((c->mxcsr >> 13) & 3)' if imm & 8
                    else str(imm & 3))
            if m == 'roundss':
                return ['{ XMM _s = %s; c->xmm[%d] = _s;'
                        ' c->xmm[%d].f32[0] = (float)x2_round((double)_s.f32[0], %s); }'
                        % (src, k, k, mode)]
            return ['{ XMM _s = %s; c->xmm[%d] = _s;'
                    ' c->xmm[%d].f64[0] = x2_round(_s.f64[0], %s); }'
                    % (src, k, k, mode)]

        if m == 'pmaddubsw':
            k = self._xi(d)
            out = ['{ XMM _a = c->xmm[%d], _b = %s; int32_t _t;' % (k, self._xm(insn, s))]
            for i in range(8):
                out.append(' _t = (int32_t)_a.i8[%d] * (int32_t)_b.u8[%d]'
                           ' + (int32_t)_a.i8[%d] * (int32_t)_b.u8[%d];'
                           ' c->xmm[%d].i16[%d] = (int16_t)(_t < -32768 ? -32768'
                           ' : _t > 32767 ? 32767 : _t);'
                           % (2 * i, 2 * i, 2 * i + 1, 2 * i + 1, k, i))
            out.append(' }')
            return [''.join(out)]

        if m in ('ldmxcsr',):
            return ['c->mxcsr = rd32(%s);' % self.addr_expr(insn, d)]
        if m in ('stmxcsr',):
            return ['wr32(%s, c->mxcsr);' % self.addr_expr(insn, d)]

        if m in PSHIFT and len(ops) == 2 and self._is_xmm(ops[1]):
            fld, n, kind = PSHIFT[m]
            bits = int(fld[1:])
            ict = 'int%d_t' % bits
            k = self._xi(d)
            out = ['{ XMM _a = c->xmm[%d], _c = %s; uint64_t _n = _c.u64[0];'
                   % (k, self._xm(insn, s))]
            for i in range(n):
                if kind == 'a':
                    out.append(' c->xmm[%d].%s[%d] = (%s)(_n < %d ?'
                               ' ((%s)_a.%s[%d] >> _n) : ((%s)_a.%s[%d] >> %d));'
                               % (k, fld, i, ict, bits, ict, fld, i, ict, fld, i,
                                  bits - 1))
                elif kind == 'l':
                    out.append(' c->xmm[%d].%s[%d] = (_n < %d) ?'
                               ' (%s)(_a.%s[%d] << _n) : 0;'
                               % (k, fld, i, bits, ict.replace('int', 'uint'),
                                  fld, i))
                else:
                    out.append(' c->xmm[%d].%s[%d] = (_n < %d) ?'
                               ' (_a.%s[%d] >> _n) : 0;'
                               % (k, fld, i, bits, 'u' + fld[1:], i))
            out.append(' }')
            return [''.join(out)]

        # ---- packed integer ----
        if m in PLANE:
            fld, n, op = PLANE[m]
            k = self._xi(d)
            out = ['{ XMM _s = %s;' % self._xm(insn, s)]
            for i in range(n):
                out.append(' c->xmm[%d].%s[%d] %s= _s.%s[%d];' % (k, fld, i, op, fld, i))
            out.append(' }')
            return [''.join(out)]

        if m in PSAT:
            fld, n, _sgn, add, lo, hi = PSAT[m]
            k = self._xi(d)
            cast = ('int%s_t' if fld[0] == 'i' else 'uint%s_t') % fld[1:]
            out = ['{ XMM _d = c->xmm[%d], _s = %s; int64_t _v;' % (k, self._xm(insn, s))]
            for i in range(n):
                out.append(' _v = (int64_t)_d.%s[%d] %s (int64_t)_s.%s[%d];'
                           ' c->xmm[%d].%s[%d] = (%s)(_v < %d ? %d : _v > %d ? %d : _v);'
                           % (fld, i, '+' if add else '-', fld, i,
                              k, fld, i, cast, lo, lo, hi, hi))
            out.append(' }')
            return [''.join(out)]

        if m in PCMP:
            fld, n, op = PCMP[m]
            k = self._xi(d)
            ufld = 'u' + fld[1:]
            ones = (1 << (128 // n)) - 1
            out = ['{ XMM _d = c->xmm[%d], _s = %s;' % (k, self._xm(insn, s))]
            for i in range(n):
                out.append(' c->xmm[%d].%s[%d] = (_d.%s[%d] %s _s.%s[%d])'
                           ' ? UINT64_C(%d) : 0;'
                           % (k, ufld, i, fld, i, op, fld, i, ones))
            out.append(' }')
            return [''.join(out)]

        if m in PMINMAX:
            fld, n, op = PMINMAX[m]
            k = self._xi(d)
            out = ['{ XMM _d = c->xmm[%d], _s = %s;' % (k, self._xm(insn, s))]
            for i in range(n):
                out.append(' c->xmm[%d].%s[%d] = _d.%s[%d] %s _s.%s[%d]'
                           ' ? _d.%s[%d] : _s.%s[%d];'
                           % (k, fld, i, fld, i, op, fld, i, fld, i, fld, i))
            out.append(' }')
            return [''.join(out)]

        if m in PSHUF:
            fld, n, base, total = PSHUF[m]
            k = self._xi(d)
            imm = ops[2].imm & 0xFF
            sel = [(imm >> (2 * i)) & 3 for i in range(4)]
            out = ['{ XMM _s = %s;' % self._xm(insn, s)]
            # The half this form does not touch is still COPIED, because the
            # source may be memory or another register.
            for i in range(total):
                if base <= i < base + n:
                    out.append(' c->xmm[%d].%s[%d] = _s.%s[%d];'
                               % (k, fld, i, fld, base + sel[i - base]))
                else:
                    out.append(' c->xmm[%d].%s[%d] = _s.%s[%d];' % (k, fld, i, fld, i))
            out.append(' }')
            return [''.join(out)]

        if m in ('pmullw', 'pmulhw', 'pmulhuw'):
            k = self._xi(d)
            fld = 'u16' if m == 'pmulhuw' else 'i16'
            # x2ios: unsigned lanes multiply in uint32 - 0xFFFF * 0xFFFF overflows int32
            wide = 'uint32_t' if m == 'pmulhuw' else 'int32_t'
            shift = 0 if m == 'pmullw' else 16
            out = ['{ XMM _d = c->xmm[%d], _s = %s;' % (k, self._xm(insn, s))]
            for i in range(8):
                out.append(' c->xmm[%d].u16[%d] = (uint16_t)(((%s)_d.%s[%d] *'
                           ' (%s)_s.%s[%d]) >> %d);'
                           % (k, i, wide, fld, i, wide, fld, i, shift))
            out.append(' }')
            return [''.join(out)]

        if m == 'pmuludq':
            # x2ios: low dword of each qword lane, multiplied to a full 64 bits
            k = self._xi(d)
            return ['{ XMM _d = c->xmm[%d], _s = %s; c->xmm[%d].u64[0] = (uint64_t)_d.u32[0] * _s.u32[0];'
                    ' c->xmm[%d].u64[1] = (uint64_t)_d.u32[2] * _s.u32[2]; }' % (k, self._xm(insn, s), k, k)]

        if m == 'pmaddubsw':
            # x2ios: unsigned bytes of the destination times signed bytes of the
            # source, adjacent products added with signed 16-bit saturation
            k = self._xi(d)
            out = ['{ XMM _d = c->xmm[%d], _s = %s; int32_t _t;' % (k, self._xm(insn, s))]
            for i in range(8):
                out.append(' _t = (int32_t)_d.u8[%d] * _s.i8[%d] + (int32_t)_d.u8[%d] * _s.i8[%d];'
                           ' c->xmm[%d].i16[%d] = (int16_t)(_t > 32767 ? 32767 : _t < -32768 ? -32768 : _t);'
                           % (2 * i, 2 * i, 2 * i + 1, 2 * i + 1, k, i))
            out.append(' }')
            return [''.join(out)]

        if m in ('movsldup', 'movshdup'):
            k = self._xi(d)
            o = 0 if m == 'movsldup' else 1
            return ['{ XMM _s = %s; c->xmm[%d].u32[0] = _s.u32[%d]; c->xmm[%d].u32[1] = _s.u32[%d];'
                    ' c->xmm[%d].u32[2] = _s.u32[%d]; c->xmm[%d].u32[3] = _s.u32[%d]; }'
                    % (self._xm(insn, s), k, o, k, o, k, 2 + o, k, 2 + o)]

        if m in ('addsubps', 'addsubpd'):
            # even lanes subtract, odd lanes add
            k = self._xi(d)
            fld, n = ('f32', 4) if m == 'addsubps' else ('f64', 2)
            out = ['{ XMM _s = %s;' % self._xm(insn, s)]
            for i in range(n):
                out.append(' c->xmm[%d].%s[%d] %s= _s.%s[%d];' % (k, fld, i, '+' if i & 1 else '-', fld, i))
            out.append(' }')
            return [''.join(out)]

        if m == 'pmaddwd':
            k = self._xi(d)
            out = ['{ XMM _d = c->xmm[%d], _s = %s;' % (k, self._xm(insn, s))]
            for i in range(4):
                out.append(' c->xmm[%d].i32[%d] = (int32_t)_d.i16[%d] * _s.i16[%d]'
                           ' + (int32_t)_d.i16[%d] * _s.i16[%d];'
                           % (k, i, 2 * i, 2 * i, 2 * i + 1, 2 * i + 1))
            out.append(' }')
            return [''.join(out)]

        if m in ('pavgb', 'pavgw'):
            k = self._xi(d)
            fld, n = ('u8', 16) if m == 'pavgb' else ('u16', 8)
            cast = 'uint8_t' if m == 'pavgb' else 'uint16_t'
            out = ['{ XMM _d = c->xmm[%d], _s = %s;' % (k, self._xm(insn, s))]
            for i in range(n):
                out.append(' c->xmm[%d].%s[%d] = (%s)(((uint32_t)_d.%s[%d] +'
                           ' _s.%s[%d] + 1) >> 1);'
                           % (k, fld, i, cast, fld, i, fld, i))
            out.append(' }')
            return [''.join(out)]

        if m == 'pmovmskb':
            n = self._xi(s)
            expr = ' | '.join('((uint32_t)(c->xmm[%d].u8[%d] >> 7) << %d)'
                              % (n, i, i) for i in range(16))
            return [self.dst_write(insn, d, '(%s)' % expr)]

        if m in ('pslldq', 'psrldq'):
            # A whole-register BYTE shift, not a lane shift - the one member of
            # the family whose count is in bytes.
            k = self._xi(d)
            nb = min(ops[1].imm & 0xFF, 16)
            left = m == 'pslldq'
            out = ['{ XMM _d = c->xmm[%d];' % k]
            for i in range(16):
                src = i - nb if left else i + nb
                out.append(' c->xmm[%d].u8[%d] = %s;'
                           % (k, i, ('_d.u8[%d]' % src) if 0 <= src < 16 else '0'))
            out.append(' }')
            return [''.join(out)]

        if m == 'pshufb':
            k = self._xi(d)
            out = ['{ XMM _d = c->xmm[%d], _s = %s;' % (k, self._xm(insn, s))]
            for i in range(16):
                out.append(' c->xmm[%d].u8[%d] = (_s.u8[%d] & 0x80) ? 0 :'
                           ' _d.u8[_s.u8[%d] & 15];' % (k, i, i, i))
            out.append(' }')
            return [''.join(out)]

        if m == 'pextrw':
            n = self._xi(s)
            return [self.dst_write(insn, d,
                                   '(uint32_t)c->xmm[%d].u16[%d]'
                                   % (n, ops[2].imm & 7))]

        if m == 'pinsrw':
            k = self._xi(d)
            return ['c->xmm[%d].u16[%d] = (uint16_t)(%s);'
                    % (k, ops[2].imm & 7, self.src(insn, s))]

        if m in PUNPCK:
            fld, n, base = PUNPCK[m]
            k = self._xi(d)
            out = ['{ XMM _d = c->xmm[%d], _s = %s;' % (k, self._xm(insn, s))]
            for i in range(n):
                out.append(' c->xmm[%d].%s[%d] = _d.%s[%d];'
                           % (k, fld, 2 * i, fld, base + i))
                out.append(' c->xmm[%d].%s[%d] = _s.%s[%d];'
                           % (k, fld, 2 * i + 1, fld, base + i))
            out.append(' }')
            return [''.join(out)]

        if m in PACK:
            sf, df, n, lo, hi = PACK[m]
            k = self._xi(d)
            out = ['{ XMM _d = c->xmm[%d], _s = %s; int64_t _v;' % (k, self._xm(insn, s))]
            for i in range(2 * n):
                src = '_d' if i < n else '_s'
                j = i if i < n else i - n
                cast = ('int%s_t' if df[0] == 'i' else 'uint%s_t') % df[1:]
                out.append(' _v = %s.%s[%d];'
                           ' c->xmm[%d].%s[%d] = (%s)(_v < %d ? %d : _v > %d ? %d : _v);'
                           % (src, sf, j, k, df, i, cast, lo, lo, hi, hi))
            out.append(' }')
            return [''.join(out)]

        if m in PSHIFT:
            fld, n, kind = PSHIFT[m]
            k = self._xi(d)
            if s.type == X86_OP_IMM:
                cnt = 'UINT64_C(%d)' % (s.imm & 0xFF)
            elif self._is_xmm(s):
                cnt = 'c->xmm[%d].u64[0]' % self._xi(s)
            else:
                # x2ios: m128 count operand - the count is its low quadword
                cnt = 'rd64(%s)' % self.addr_expr(insn, s)
            width = {'u16': 16, 'i16': 16, 'u32': 32, 'i32': 32, 'u64': 64}[fld]
            out = ['{ uint64_t _n = %s;' % cnt]
            # A count at or past the width zeroes the lanes, except for an
            # arithmetic shift, which saturates to the sign. Not an edge case:
            # `psrad xmm, 31` broadcasting a sign mask is the idiom this family
            # is mostly used for, and 31 is one short of the cliff.
            if kind == 'a':
                out.append(' if (_n > %d) _n = %d;' % (width - 1, width - 1))
                body = ' c->xmm[%d].%s[%%d] = (%s)(c->xmm[%d].%s[%%d] >> _n);' \
                       % (k, fld, fld.replace('i', 'int') + '_t', k, fld)
            else:
                out.append(' if (_n > %d) _n = %d;' % (width, width))
                op = '<<' if kind == 'l' else '>>'
                body = ' c->xmm[%d].%s[%%d] = _n == %d ? 0 :' \
                       ' (c->xmm[%d].%s[%%d] %s _n);' \
                       % (k, fld, width, k, fld, op)
            for i in range(n):
                out.append(body % (i, i))
            out.append(' }')
            return [''.join(out)]

        if m == 'psadbw':
            # x2ios: 16 bytes as two halves, each summed as |a-b| per byte
            k = self._xi(d)
            out = ['{ XMM _d = c->xmm[%d], _s = %s; uint64_t _t0 = 0, _t1 = 0; int _i;'
                   % (k, self._xm(insn, s))]
            out.append(' for (_i = 0; _i < 8; _i++) _t0 += (uint64_t)'
                       '(_d.u8[_i] > _s.u8[_i] ? _d.u8[_i] - _s.u8[_i] : _s.u8[_i] - _d.u8[_i]);')
            out.append(' for (_i = 8; _i < 16; _i++) _t1 += (uint64_t)'
                       '(_d.u8[_i] > _s.u8[_i] ? _d.u8[_i] - _s.u8[_i] : _s.u8[_i] - _d.u8[_i]);')
            out.append(' c->xmm[%d].u64[0] = _t0; c->xmm[%d].u64[1] = _t1; }' % (k, k))
            return [''.join(out)]

        if m == 'palignr':
            # x2ios: (DEST:SRC) >> imm bytes, low 128 bits kept
            k = self._xi(d)
            imm = ops[2].imm & 0xFF
            return ['{ XMM _d = c->xmm[%d], _s = %s; uint8_t _t[32];'
                    ' memcpy(_t, _s.u8, 16); memcpy(_t + 16, _d.u8, 16);'
                    ' memcpy(c->xmm[%d].u8, _t + %d, 16); }'
                    % (k, self._xm(insn, s), k, imm)]

        # ---- scalar moves ----
        if m in ('movss', 'movsd'):
            wide = m == 'movsd'
            rd_ = self._sd if wide else self._ss
            if self._is_xmm(d) and self._is_xmm(s):
                return ['%s = %s;' % (rd_(insn, d), rd_(insn, s))]
            if self._is_xmm(d):
                return ['sse_load_s%s(&c->xmm[%d], %s);'
                        % ('d' if wide else 's', self._xi(d), rd_(insn, s))]
            st = 'wrsd' if wide else 'wrss'
            return ['%s(%s, %s);' % (st, self.addr_expr(insn, d), rd_(insn, s))]

        if m == 'movd':
            if self._is_xmm(d):
                n = self._xi(d)
                return ['c->xmm[%d].u64[0] = (uint32_t)(%s); c->xmm[%d].u64[1] = 0;'
                        % (n, self.src(insn, s), n)]
            return [self.dst_write(insn, d, 'c->xmm[%d].u32[0]' % self._xi(s))]

        if m == 'movq':
            # On x64 movq also moves a whole 64-bit GPR to/from an xmm lane,
            # which the 32-bit lifter never sees.
            if self._is_xmm(d) and self._is_xmm(s):
                return ['c->xmm[%d].u64[0] = c->xmm[%d].u64[0]; c->xmm[%d].u64[1] = 0;'
                        % (self._xi(d), self._xi(s), self._xi(d))]
            if self._is_xmm(d):
                n = self._xi(d)
                if s.type == X86_OP_REG:
                    return ['c->xmm[%d].u64[0] = %s; c->xmm[%d].u64[1] = 0;'
                            % (n, reg_read(self.rname(s.reg)), n)]
                return ['c->xmm[%d].u64[0] = rd64(%s); c->xmm[%d].u64[1] = 0;'
                        % (n, self.addr_expr(insn, s), n)]
            if d.type == X86_OP_REG and not self._is_xmm(d):
                return [reg_write(self.rname(d.reg), 'c->xmm[%d].u64[0]' % self._xi(s))]
            return ['wr64(%s, c->xmm[%d].u64[0]);'
                    % (self.addr_expr(insn, d), self._xi(s))]

        # ---- 128-bit moves ----
        if m in SSE_MOV128 or m in SSE64_MOV128:
            if self._is_xmm(d):
                return ['c->xmm[%d] = %s;' % (self._xi(d), self._xm(insn, s))]
            return ['wrxm(%s, c->xmm[%d]);' % (self.addr_expr(insn, d), self._xi(s))]

        # ---- 64-bit half moves ----
        if m in ('movlps', 'movlpd'):
            if self._is_xmm(d):
                return ['c->xmm[%d].u64[0] = rd64(%s);'
                        % (self._xi(d), self.addr_expr(insn, s))]
            return ['wr64(%s, c->xmm[%d].u64[0]);'
                    % (self.addr_expr(insn, d), self._xi(s))]
        if m in ('movhps', 'movhpd'):
            if self._is_xmm(d):
                return ['c->xmm[%d].u64[1] = rd64(%s);'
                        % (self._xi(d), self.addr_expr(insn, s))]
            return ['wr64(%s, c->xmm[%d].u64[1]);'
                    % (self.addr_expr(insn, d), self._xi(s))]
        if m == 'movhlps':
            return ['c->xmm[%d].u64[0] = c->xmm[%d].u64[1];'
                    % (self._xi(d), self._xi(s))]
        if m == 'movlhps':
            return ['c->xmm[%d].u64[1] = c->xmm[%d].u64[0];'
                    % (self._xi(d), self._xi(s))]

        # ---- bitwise over the whole register ----
        if m in SSE_BITWISE:
            op = SSE_BITWISE[m]
            n = self._xi(d)
            if op == 'andn':
                lanes = ('c->xmm[%d].u64[0] = ~c->xmm[%d].u64[0] & _s.u64[0];'
                         ' c->xmm[%d].u64[1] = ~c->xmm[%d].u64[1] & _s.u64[1];'
                         % (n, n, n, n))
            else:
                lanes = ('c->xmm[%d].u64[0] %s= _s.u64[0];'
                         ' c->xmm[%d].u64[1] %s= _s.u64[1];' % (n, op, n, op))
            return ['{ XMM _s = %s; %s }' % (self._xm(insn, s), lanes)]

        # ---- scalar arithmetic ----
        if m[:-2] in SSE_ARITH and m[-2:] in ('ss', 'sd'):
            wide = m[-2:] == 'sd'
            rd_ = self._sd if wide else self._ss
            return ['%s = %s %s %s;' % (rd_(insn, d), rd_(insn, d),
                                        SSE_ARITH[m[:-2]], rd_(insn, s))]

        # ---- packed arithmetic ----
        #
        # Source into a local first: `mulps xmm0, xmm0` is ordinary code and the
        # lanes alias. Writing lane 0 before reading lane 1 of the same register
        # would be right by luck here but not for shufps below, so both do it.
        if m in PACKED_ARITH:
            op, fld, lanes = PACKED_ARITH[m]
            n = self._xi(d)
            body = ' '.join('c->xmm[%d].%s[%d] = c->xmm[%d].%s[%d] %s _s.%s[%d];'
                            % (n, fld, i, n, fld, i, op, fld, i)
                            for i in range(lanes))
            return ['{ XMM _s = %s; %s }' % (self._xm(insn, s), body)]

        if m in PACKED_MINMAX:
            fn, fld, lanes = PACKED_MINMAX[m]
            n = self._xi(d)
            body = ' '.join('c->xmm[%d].%s[%d] = %s(c->xmm[%d].%s[%d], _s.%s[%d]);'
                            % (n, fld, i, fn, n, fld, i, fld, i)
                            for i in range(lanes))
            return ['{ XMM _s = %s; %s }' % (self._xm(insn, s), body)]

        if m in ('sqrtss', 'sqrtsd'):
            wide = m == 'sqrtsd'
            rd_ = self._sd if wide else self._ss
            return ['%s = %s(%s);' % (rd_(insn, d), 'sqrt' if wide else 'sqrtf',
                                      rd_(insn, s))]
        if m == 'sqrtpd':
            n = self._xi(d)
            body = ' '.join('c->xmm[%d].f64[%d] = sqrt(_s.f64[%d]);' % (n, i, i)
                            for i in range(2))
            return ['{ XMM _s = %s; %s }' % (self._xm(insn, s), body)]
        if m == 'sqrtps':
            n = self._xi(d)
            body = ' '.join('c->xmm[%d].f32[%d] = sqrtf(_s.f32[%d]);' % (n, i, i)
                            for i in range(4))
            return ['{ XMM _s = %s; %s }' % (self._xm(insn, s), body)]

        if m in ('rsqrtss', 'rcpss'):
            fn = 'sse_rsqrt' if m == 'rsqrtss' else 'sse_rcp'
            return ['%s = %s(%s);' % (self._ss(insn, d), fn, self._ss(insn, s))]
        if m in ('rsqrtps', 'rcpps'):
            fn = 'sse_rsqrt' if m == 'rsqrtps' else 'sse_rcp'
            n = self._xi(d)
            body = ' '.join('c->xmm[%d].f32[%d] = %s(_s.f32[%d]);' % (n, i, fn, i)
                            for i in range(4))
            return ['{ XMM _s = %s; %s }' % (self._xm(insn, s), body)]

        if m in ('minss', 'maxss', 'minsd', 'maxsd'):
            wide = m.endswith('sd')
            rd_ = self._sd if wide else self._ss
            fn = 'sse_%s%s' % (m[:3], 'd' if wide else 'f')
            return ['%s = %s(%s, %s);' % (rd_(insn, d), fn,
                                          rd_(insn, d), rd_(insn, s))]

        # ---- compares that set flags ----
        if m in ('ucomiss', 'comiss', 'ucomisd', 'comisd'):
            rd_ = self._sd if m.endswith('sd') else self._ss
            return ['sse_compare(c, %s, %s);' % (rd_(insn, d), rd_(insn, s))]

        # ---- compares that write a mask ----
        mm = SSE_CMP_RE.match(m)
        if mm and mm.group(2) in ('ss', 'sd'):
            pred, width = mm.group(1), mm.group(2)
            wide = width == 'sd'
            rd_ = self._sd if wide else self._ss
            ctype = 'double' if wide else 'float'
            n = self._xi(d)
            lane = 'c->xmm[%d].u64[0]' % n if wide else 'c->xmm[%d].u32[0]' % n
            ones = '~(uint64_t)0' if wide else '0xFFFFFFFFu'
            zero = '(uint64_t)0' if wide else '0u'
            return ['{ %s _a = %s, _b = %s; %s = %s ? %s : %s; }'
                    % (ctype, rd_(insn, d), rd_(insn, s), lane,
                       SSE_CMP_PRED[pred], ones, zero)]

        pm = PACKED_CMP_RE.match(m)
        if pm:
            pred, width = pm.group(1), pm.group(2)
            wide = width == 'pd'
            fld, ufld, lanes = ('f64', 'u64', 2) if wide else ('f32', 'u32', 4)
            ctype = 'double' if wide else 'float'
            ones = '~(uint64_t)0' if wide else '0xFFFFFFFFu'
            zero = '(uint64_t)0' if wide else '0u'
            n = self._xi(d)
            body = []
            for i in range(lanes):
                body.append('{ %s _a = c->xmm[%d].%s[%d], _b = _s.%s[%d];'
                            ' c->xmm[%d].%s[%d] = %s ? %s : %s; }'
                            % (ctype, n, fld, i, fld, i,
                               n, ufld, i, SSE_CMP_PRED[pred], ones, zero))
            return ['{ XMM _s = %s; %s }' % (self._xm(insn, s), ' '.join(body))]

        # ---- shuffles and unpacks ----
        #
        # shufps takes its two low lanes from the DESTINATION and its two high
        # lanes from the SOURCE. That asymmetry is the instruction; reading all
        # four from one register is the mistake it invites, and it produces a
        # transform that is subtly wrong rather than obviously broken.
        if m == 'shufps' and len(ops) == 3 and ops[2].type == X86_OP_IMM:
            n, imm = self._xi(d), ops[2].imm & 0xFF
            sel = [(imm >> (2 * i)) & 3 for i in range(4)]
            return ['{ XMM _d = c->xmm[%d], _s = %s;'
                    ' c->xmm[%d].u32[0] = _d.u32[%d]; c->xmm[%d].u32[1] = _d.u32[%d];'
                    ' c->xmm[%d].u32[2] = _s.u32[%d]; c->xmm[%d].u32[3] = _s.u32[%d]; }'
                    % (n, self._xm(insn, s), n, sel[0], n, sel[1],
                       n, sel[2], n, sel[3])]
        if m == 'shufpd' and len(ops) == 3 and ops[2].type == X86_OP_IMM:
            n, imm = self._xi(d), ops[2].imm & 0xFF
            return ['{ XMM _d = c->xmm[%d], _s = %s;'
                    ' c->xmm[%d].u64[0] = _d.u64[%d]; c->xmm[%d].u64[1] = _s.u64[%d]; }'
                    % (n, self._xm(insn, s), n, imm & 1, n, (imm >> 1) & 1)]
        if m in ('unpcklps', 'unpckhps'):
            n = self._xi(d)
            lo = 0 if m == 'unpcklps' else 2
            return ['{ XMM _d = c->xmm[%d], _s = %s;'
                    ' c->xmm[%d].u32[0] = _d.u32[%d]; c->xmm[%d].u32[1] = _s.u32[%d];'
                    ' c->xmm[%d].u32[2] = _d.u32[%d]; c->xmm[%d].u32[3] = _s.u32[%d]; }'
                    % (n, self._xm(insn, s), n, lo, n, lo, n, lo + 1, n, lo + 1)]
        if m in ('unpcklpd', 'unpckhpd'):
            n = self._xi(d)
            i = 0 if m == 'unpcklpd' else 1
            return ['{ XMM _d = c->xmm[%d], _s = %s;'
                    ' c->xmm[%d].u64[0] = _d.u64[%d]; c->xmm[%d].u64[1] = _s.u64[%d]; }'
                    % (n, self._xm(insn, s), n, i, n, i)]

        if m in ('movmskps', 'movmskpd'):
            fn = 'sse_movmskps' if m == 'movmskps' else 'sse_movmskpd'
            return [self.dst_write(insn, d, '%s(&c->xmm[%d])' % (fn, self._xi(s)))]

        # ---- conversions ----
        #
        # x86-64 adds 64-bit integer forms of every cvt. Capstone reports the
        # width through the operand, so branch on that rather than on the
        # mnemonic - `cvtsi2ss xmm0, rax` and `cvtsi2ss xmm0, eax` share a name.
        if m.startswith('cvtsi2ss') or m.startswith('cvtsi2sd'):
            wide = 'sd' in m[:9]
            lane = self._sd if wide else self._ss
            isz = s.size if s is not None else 4
            cast = 'int64_t' if isz == 8 else 'int32_t'
            # The outer cast is the conversion the instruction performs, and
            # saying so explicitly matters: without it MSVC warns C4244 on every
            # one of these, and across four million lines of generated C a
            # warning that is always benign is a warning nobody reads.
            fcast = 'double' if wide else 'float'
            return ['%s = (%s)(%s)(%s);'
                    % (lane(insn, d), fcast, cast, self.src(insn, s))]
        if m in ('cvttss2si', 'cvttsd2si'):
            rd_ = self._sd if m.startswith('cvttsd') else self._ss
            fn = 'sse_cvtt_i64' if d.size == 8 else 'sse_cvtt_i32'
            return [self.dst_write(insn, d, '%s(%s)' % (fn, rd_(insn, s)))]
        if m in ('cvtss2si', 'cvtsd2si'):
            rd_ = self._sd if m.startswith('cvtsd') else self._ss
            fn = 'sse_cvtt_i64' if d.size == 8 else 'sse_cvtt_i32'
            return [self.dst_write(insn, d, '%s(nearbyint(%s))' % (fn, rd_(insn, s)))]
        if m == 'cvtss2sd':
            return ['c->xmm[%d].f64[0] = %s;' % (self._xi(d), self._ss(insn, s))]
        if m == 'cvtsd2ss':
            return ['c->xmm[%d].f32[0] = (float)(%s);' % (self._xi(d), self._sd(insn, s))]

        if m in ('cvtdq2ps', 'cvtps2dq', 'cvttps2dq'):
            n = self._xi(d)
            body = []
            for i in range(4):
                if m == 'cvtdq2ps':
                    body.append('c->xmm[%d].f32[%d] = (float)_s.i32[%d];' % (n, i, i))
                elif m == 'cvttps2dq':
                    body.append('c->xmm[%d].i32[%d] = sse_cvtt_i32(_s.f32[%d]);' % (n, i, i))
                else:
                    body.append('c->xmm[%d].i32[%d] = sse_cvtt_i32(nearbyintf(_s.f32[%d]));'
                                % (n, i, i))
            return ['{ XMM _s = %s; %s }' % (self._xm(insn, s), ' '.join(body))]

        if m == 'cvtdq2pd':
            # Two ints from the LOW 64 bits, two doubles out.
            n = self._xi(d)
            return ['{ XMM _s = %s; int32_t _a = _s.i32[0], _b = _s.i32[1];'
                    ' c->xmm[%d].f64[0] = _a; c->xmm[%d].f64[1] = _b; }'
                    % (self._xm(insn, s), n, n)]

        if m == 'cvtps2pd':
            n = self._xi(d)
            if self._is_xmm(s):
                j = self._xi(s)
                return ['{ float _a = c->xmm[%d].f32[0], _b = c->xmm[%d].f32[1];'
                        ' c->xmm[%d].f64[0] = _a; c->xmm[%d].f64[1] = _b; }'
                        % (j, j, n, n)]
            return ['{ uint64_t _p = %s; float _a = rdf32(_p), _b = rdf32(_p + 4u);'
                    ' c->xmm[%d].f64[0] = _a; c->xmm[%d].f64[1] = _b; }'
                    % (self.addr_expr(insn, s), n, n)]

        if m == 'cvtpd2ps':
            n = self._xi(d)
            return ['{ XMM _s = %s;'
                    ' c->xmm[%d].f32[0] = (float)_s.f64[0];'
                    ' c->xmm[%d].f32[1] = (float)_s.f64[1];'
                    ' c->xmm[%d].i32[2] = 0; c->xmm[%d].i32[3] = 0; }'
                    % (self._xm(insn, s), n, n, n, n)]

        # MXCSR: rounding mode and the flush-to-zero bits. The lifted build does
        # all its arithmetic in C at the host's rounding mode, so storing and
        # reloading the register is honest bookkeeping and changing rounding is
        # not modelled - which is right as long as the game only saves and
        # restores it, and that is what these six sites do.
        if m == 'stmxcsr':
            return [self.wr(insn, d, 'c->mxcsr')]
        if m == 'ldmxcsr':
            return ['c->mxcsr = %s;' % self.rd(insn, d)]

        return [_todo(ea, 'sse %s %s' % (m, insn.op_str))]

    # ---- per-instruction translation --------------------------------------
    def translate(self, insn, labels):
        lines = self._translate(insn, labels)
        m = insn.mnemonic
        # x2ios: a lock-prefixed read-modify-write must stay atomic once threads run
        # on more than one core. xadd/cmpxchg/xchg already lift to atomics.
        if m.startswith('lock ') and m.split()[-1] not in LOCK_NATIVE:
            lines = [_lock_rmw(l, insn) for l in lines]
        return lines

    def _translate(self, insn, labels):
        m = insn.mnemonic
        ops = insn.operands
        ea = insn.address
        nxt = insn.address + insn.size

        if m.startswith('lock '):
            m = m[5:]

        # An F3/F2 prefix is only a REP on a string instruction. On anything
        # else it is a hint, and the one that matters is `repz ret` (F3 C3) -
        # AMD's branch-prediction idiom for a plain `ret`, which MSVC emits at
        # every branch target that returns. 1,899 of them in this binary, and
        # left unstripped every one becomes an abort at the point a function
        # tries to return.
        _p = m.split()
        if len(_p) > 1 and _p[0] in REP_PREFIXES and _p[-1] not in STRING_OPS64:
            m = _p[-1]

        def two():
            return ops[0], ops[1]

        def sz0():
            return ops[0].size

        # x87 and MMX are not modelled - see the module docstring. Caught here
        # so they cannot fall through into a same-named integer handler.
        if m[0] == 'f' and m not in ('fs',):
            return [_todo(ea, '%s %s (x87 not modelled)' % (m, insn.op_str))]

        if m == 'tzcnt':
            # x2ios: BMI1 count-trailing-zeros; CF=1 and result=width when the
            # source is zero (same flags/result as rep bsf on every CPU that
            # implements it, and the defined result Intel specifies here).
            d, s = ops
            src = self.src(insn, s)
            out = ('{ uint64_t _v = (uint64_t)(%s); uint32_t _n = 0;' % src)
            out += (' if (!_v) { _n = %d; c->cf = 1; } else { c->cf = 0;' % (64 if d.size == 8 else 32))
            out += ' while (!(_v & 1)) { _v >>= 1; _n++; } } c->zf = _n == 0;'
            return [out + ' ' + self.dst_write(insn, d, '_n') + ' }']

        if m in ('rdsspq', 'rdsspd'):
            # CET shadow stacks are not modelled. RDSSPD/Q reads 0 when
            # CR4.CET is clear, which is what the host pretends to be; the
            # CRT's longjmp then takes its legacy path instead of the CET one.
            return [self.dst_write(insn, ops[0], '0ull')]

        if m == 'xgetbv':
            # no XSAVE state is exposed; XCR0 bit 0 (x87) is the only one set
            return ['c->rax = 1; c->rdx = 0;']

        if m in ('lfence', 'sfence', 'mfence'):
            # x86 load/store ordering is already what the TSO memory model
            # emits. On an AArch64 host these must become acquire/release
            # fences (see docs/reference/cpu.md, memory model).
            return ['/* %s: covered by the TSO memory model */' % m]

        if m == 'cmpxchg16b':
            # 16-byte compare-exchange: ZF=1 on store, else RDX:RAX get the
            # observed value.  The host helper serializes (see cpu64.h).
            return ['{ uint64_t _lo = c->rax, _hi = c->rdx;'
                    ' int _ok = x2_cmpxchg16b(%s, &_lo, &_hi, c->rbx, c->rcx);'
                    ' c->zf = _ok ? 1 : 0;'
                    ' if (!_ok) { c->rax = _lo; c->rdx = _hi; } }'
                    % self.addr_expr(insn, ops[0])]

        if m in ('shlx', 'shrx', 'sarx'):
            # BMI2: shift by the low six bits of the third operand, no flags.
            d2, s2 = ops[0], ops[1]
            cnt = self.src(insn, ops[2])
            if m == 'sarx':
                val = '(uint64_t)((int64_t)%s >> (%s & 63))' % (
                    self.src_ext(insn, s2, s2.size), cnt)
            else:
                val = '(%s %s (%s & 63))' % (
                    self.src_ext(insn, s2, s2.size),
                    '<<' if m == 'shlx' else '>>', cnt)
            return [self.dst_write(insn, d2, val)]

        if m == 'lzcnt':
            dest, src = ops[0], ops[1]
            bits = dest.size * 8
            return ['{ uint64_t _v = %s & 0x%Xull; int _n = 0;'
                    ' while (_n < %d && !((_v >> (%d - _n)) & 1)) _n++;'
                    ' c->cf = (_v == 0); c->zf = (_v == 0);'
                    ' c->of = c->sf = c->af = c->pf = 0; %s }'
                    % (self.src(insn, src), (1 << bits) - 1, bits, bits - 1,
                       self.dst_write(insn, dest, '_n' if dest.size == 8
                                      else '(uint32_t)_n'))]

        if self.is_mmx(insn):
            return self.mmx(insn)

        if self.is_vex(insn):
            return self.vex(insn)

        if self.is_sse(insn):
            return self.sse(insn)

        if m.startswith('prefetch'):
            return ['/* prefetch: hint only */']

        if m.startswith('cmov'):
            cond = self._cond('j' + m[4:])
            if cond:
                d, sop = ops[0], ops[1]
                # A 32-bit destination is zero-extended EVEN WHEN THE CONDITION
                # IS FALSE. The hardware always writes the register - with the
                # source or with the destination's own old value - and a 32-bit
                # write always clears bits 63:32. Guarding the write with an
                # `if` skips that, leaving a stale high half that the next
                # address computation folds in. Caught by difftest64 against
                # the real CPU; it is invisible in any test that only checks
                # the taken path.
                if d.size == 4:
                    return [self.dst_write(
                        insn, d, '(%s) ? (uint32_t)(%s) : %s'
                                 % (cond, self.src(insn, sop),
                                    self._read_dst(insn, d)))]
                return ['if (%s) { %s }'
                        % (cond, self.dst_write(insn, d, self.src(insn, sop)))]

        # ---- data movement ----
        if m in ('mov', 'movabs', 'movnti'):   # x2ios: movnti is a plain store here (no cache to bypass)
            d, s = two()
            return [self.dst_write(insn, d, self.src_ext(insn, s, d.size))]
        if m == 'lea':
            d, s = two()
            # `lea r64, [rip+disp]` is how x64 takes an address, and when the
            # address is code it is a function pointer - a sort predicate, a
            # callback, a hand-built vtable. Nothing CALLS those, and they do
            # not appear in .reloc either because the address is computed and
            # not stored, so the catalog has no other way to learn about them.
            # Recorded rather than acted on here: generate64 decides which of
            # them really are entries.
            if s.type == X86_OP_MEM and s.mem.base == X86_REG_RIP:
                self.lea_targets.add(
                    (insn.address + insn.size + s.mem.disp) & 0xFFFFFFFFFFFFFFFF)
            return [reg_write(self.rname(d.reg), self.addr_expr(insn, s))]
        if m == 'movzx':
            d, s = two()
            return [self.dst_write(insn, d, '(%s)' % self.src(insn, s))]
        if m == 'movsx':
            d, s = two()
            cast = {1: 'int8_t', 2: 'int16_t', 4: 'int32_t'}[s.size]
            wide = 'int64_t' if d.size == 8 else 'int32_t'
            return [self.dst_write(insn, d, '(uint64_t)(%s)(%s)(%s)'
                                   % (wide, cast, self.src(insn, s)))]
        if m == 'movsxd':
            # The 64-bit-only sign extend: 32 -> 64. A compiler emits it for
            # every `int` used as an array index, so it is 30k instructions
            # here. Reading it as a zero extend breaks every negative index.
            d, s = two()
            return [self.dst_write(insn, d, '(uint64_t)(int64_t)(int32_t)(%s)'
                                   % self.src(insn, s))]

        # ---- arithmetic / logic ----
        if m in ('add', 'sub', 'and', 'or', 'xor', 'adc', 'sbb'):
            d, s = two()
            sz = sz0()
            a = self._read_dst(insn, d)
            b = self.src_ext(insn, s, sz)
            if m == 'add':
                r = 'flags_add(c, %s, %s, %d)' % (a, b, sz)
            elif m == 'sub':
                r = 'flags_sub(c, %s, %s, %d)' % (a, b, sz)
            elif m == 'adc':
                r = 'flags_adc(c, %s, %s, %d)' % (a, b, sz)
            elif m == 'sbb':
                r = 'flags_sbb(c, %s, %s, %d)' % (a, b, sz)
            elif m == 'and':
                r = 'flags_logicz(c, %s & %s, %d)' % (a, b, sz)
            elif m == 'or':
                r = 'flags_logicz(c, %s | %s, %d)' % (a, b, sz)
            else:
                r = 'flags_logicz(c, %s ^ %s, %d)' % (a, b, sz)
            return [self.dst_write(insn, d, r)]
        if m == 'cmp':
            d, s = two()
            return ['flags_sub(c, %s, %s, %d);'
                    % (self._read_dst(insn, d), self.src_ext(insn, s, d.size), d.size)]
        if m == 'test':
            d, s = two()
            return ['flags_logicz(c, %s & %s, %d);'
                    % (self._read_dst(insn, d), self.src_ext(insn, s, d.size), d.size)]
        if m == 'inc':
            d = ops[0]
            return [self.dst_write(insn, d, 'flags_incs(c, %s, %d)'
                                   % (self._read_dst(insn, d), d.size))]
        if m == 'dec':
            d = ops[0]
            return [self.dst_write(insn, d, 'flags_decs(c, %s, %d)'
                                   % (self._read_dst(insn, d), d.size))]
        if m == 'neg':
            d = ops[0]
            return [self.dst_write(insn, d, 'flags_sub(c, 0, %s, %d)'
                                   % (self._read_dst(insn, d), d.size))]
        if m == 'not':
            d = ops[0]
            return [self.dst_write(insn, d, '(~(%s))' % self._read_dst(insn, d))]

        if m in ('shl', 'sal', 'shr', 'sar'):
            d = ops[0]
            cnt = self.src(insn, ops[1]) if len(ops) > 1 else '1'
            fn = {'shl': 'op_shl', 'sal': 'op_shl', 'shr': 'op_shr', 'sar': 'op_sar'}[m]
            return [self.dst_write(insn, d, '%s(c, %s, %s, %d)'
                                   % (fn, self._read_dst(insn, d), cnt, d.size))]
        if m in ('rol', 'ror', 'rcl', 'rcr'):
            d = ops[0]
            cnt = self.src(insn, ops[1]) if len(ops) > 1 else '1'
            fn = 'op_' + m
            return [self.dst_write(insn, d, '%s(c, %s, %s, %d)'
                                   % (fn, self._read_dst(insn, d), cnt, d.size))]
        if m in ('shld', 'shrd'):
            d, s2 = ops[0], ops[1]
            cnt = self.src(insn, ops[2]) if len(ops) > 2 else 'R8L(c->rcx)'
            fn = 'op_shld' if m == 'shld' else 'op_shrd'
            return [self.dst_write(insn, d, '%s(c, %s, %s, %s, %d)'
                                   % (fn, self._read_dst(insn, d),
                                      self.src(insn, s2), cnt, d.size))]

        if m in ('bt', 'bts', 'btr', 'btc'):
            d, s = two()
            fn = 'op_' + m
            if m == 'bt':
                return ['%s(c, %s, %s, %d);'
                        % (fn, self._read_dst(insn, d), self.src(insn, s), d.size)]
            return [self.dst_write(insn, d, '%s(c, %s, %s, %d)'
                                   % (fn, self._read_dst(insn, d),
                                      self.src(insn, s), d.size))]
        if m == 'rdtsc':
            # x2ios: a monotonic host counter (1 GHz); games calibrate it against QueryPerformanceCounter
            return ['{ uint64_t _t = x2_rdtsc(); SET32(c->rax, (uint32_t)_t); SET32(c->rdx, (uint32_t)(_t >> 32)); }']
        if m == 'bswap':
            d = ops[0]
            if d.size not in (4, 8):
                raise self._bad_size(insn, d, 'bswap')
            return [self.dst_write(insn, d, 'op_bswap%d(%s)' % (d.size * 8, self._read_dst(insn, d)))]
        if m == 'popcnt':
            d, s = two()
            return [self.dst_write(insn, d, 'op_popcnt(c, %s)' % self.src(insn, s))]
        if m in ('bsf', 'bsr'):
            d, s = two()
            fn = 'op_' + m
            # A zero source means the destination is NOT WRITTEN - and with a
            # 32-bit destination that also means the usual zero-extension does
            # not happen, so the high half survives. Exactly the opposite of
            # CMOVcc, which writes (and zero-extends) even when not taken.
            # Writing unconditionally clears bits 63:32 that the hardware keeps.
            # Both were found by difftest64; neither is visible in the manual,
            # which calls the destination "undefined" here.
            return ['{ uint64_t _s = %s;' % self.src(insn, s),
                    '  if (_s) { %s }'
                    % self.dst_write(insn, d, '%s(c, %s, _s, %d)'
                                     % (fn, self._read_dst(insn, d), s.size)),
                    '  else { c->zf = 1; bitscan_undef_flags(c); } }']

        # ---- sign-extension of the accumulator ----
        # Four mnemonics, three widths, and the names do not say which is which.
        if m == 'cdqe':     # eax -> rax, sign extended
            return ['SET64(c->rax, (uint64_t)(int64_t)(int32_t)R32(c->rax));']
        if m == 'cqo':      # rax -> rdx:rax
            return ['c->rdx = ((int64_t)c->rax < 0) ? ~(uint64_t)0 : (uint64_t)0;']
        if m == 'cdq':      # eax -> edx:eax
            return ['SET32(c->rdx, (R32(c->rax) & 0x80000000u) ? 0xFFFFFFFFu : 0u);']
        if m == 'cwde':     # ax -> eax
            return ['SET32(c->rax, (uint32_t)(int32_t)(int16_t)R16(c->rax));']
        if m == 'cbw':
            return ['SET16(c->rax, (uint16_t)(int16_t)(int8_t)R8L(c->rax));']
        if m == 'cwd':
            return ['SET16(c->rdx, (R16(c->rax) & 0x8000u) ? 0xFFFFu : 0u);']

        if m == 'xchg':
            d, s = two()
            return ['{ uint64_t _t = %s; %s %s }'
                    % (self._read_dst(insn, d),
                       self.dst_write(insn, d, self.src(insn, s)),
                       self.dst_write(insn, s, '_t'))]

        # ---- interlocked ----
        if m in ('xadd', 'cmpxchg') and sz0() in (4, 8):
            d, s = two()
            sz = sz0()
            if d.type == X86_OP_MEM:
                a = self.addr_expr(insn, d)
                w = 64 if sz == 8 else 32
                acc = 'c->rax' if sz == 8 else 'R32(c->rax)'
                if m == 'xadd':
                    return ['{ uint%d_t _v = (uint%d_t)(%s);' % (w, w, self.src(insn, s)),
                            '  uint%d_t _old = atomic_xadd%d(%s, _v);' % (w, w, a),
                            '  %s' % self.dst_write(insn, s, '_old'),
                            '  flags_add(c, _old, _v, %d); }' % sz]
                return ['{ uint%d_t _old = atomic_cmpxchg%d(%s, (uint%d_t)%s, (uint%d_t)(%s));'
                        % (w, w, a, w, acc, w, self.src(insn, s)),
                        '  flags_sub(c, %s, _old, %d);' % (acc, sz),
                        '  if (_old != (uint%d_t)%s) %s }'
                        % (w, acc, reg_write('rax' if sz == 8 else 'eax', '_old'))]

        if m.startswith('set') and m not in ('setssbsy',):
            cond = self._cond('j' + m[3:])
            if cond is not None:
                return [self.dst_write(insn, ops[0], '((%s) ? 1 : 0)' % cond)]

        # ---- stack ----
        if m == 'push':
            return ['push64(c, %s);' % self.src_ext(insn, ops[0], 8)]
        if m == 'pop':
            return [self.dst_write(insn, ops[0], 'pop64(c)')]
        if m == 'pushfq':
            return ['push64(c, eflags_pack(c));']
        if m == 'popfq':
            return ['eflags_unpack(c, pop64(c));']
        if m == 'enter':
            n = ops[0].imm if ops else 0
            return ['push64(c, c->rbp); c->rbp = c->rsp; c->rsp -= %d;' % n]
        if m == 'leave':
            return ['c->rsp = c->rbp; c->rbp = pop64(c);']

        if m == 'sahf':
            return ['eflags_unpack(c, (eflags_pack(c) & ~(uint64_t)0xFF) | R8H(c->rax));']
        if m == 'lahf':
            return ['SET8H(c->rax, (uint8_t)((c->sf<<7)|(c->zf<<6)|(c->af<<4)'
                    '|(c->pf<<2)|2|c->cf));']

        # ---- multiply / divide ----
        if m == 'mul':
            s = ops[0]
            sz = s.size
            v = self.src(insn, s)
            if sz == 8:
                return ['{ uint64_t _hi, _lo = mulu64_128(c->rax, (uint64_t)(%s), &_hi);' % v,
                        '  c->rax = _lo; c->rdx = _hi; c->cf = c->of = (_hi != 0); }']
            if sz == 4:
                return ['{ uint64_t _p=(uint64_t)R32(c->rax)*(uint32_t)(%s);'
                        ' SET32(c->rax,(uint32_t)_p); SET32(c->rdx,(uint32_t)(_p>>32));'
                        ' c->cf=c->of=((_p>>32)!=0); }' % v]
            if sz == 2:
                return ['{ uint32_t _p=(uint32_t)R16(c->rax)*(uint16_t)(%s);'
                        ' SET16(c->rax,_p); SET16(c->rdx,_p>>16);'
                        ' c->cf=c->of=((_p>>16)!=0); }' % v]
            return ['{ uint16_t _p=(uint16_t)R8L(c->rax)*(uint8_t)(%s);'
                    ' SET16(c->rax,_p); c->cf=c->of=((_p>>8)!=0); }' % v]

        if m == 'imul':
            if len(ops) == 1:
                s = ops[0]
                sz = s.size
                v = self.src(insn, s)
                if sz == 8:
                    return ['{ uint64_t _hi, _lo = muls64_128((int64_t)c->rax, (int64_t)(%s), &_hi);' % v,
                            '  c->rax = _lo; c->rdx = _hi;',
                            '  c->cf = c->of = (_hi != (((int64_t)_lo < 0) ? ~(uint64_t)0 : (uint64_t)0)); }']
                if sz == 4:
                    return ['{ int64_t _p=(int64_t)(int32_t)R32(c->rax)*(int32_t)(%s);'
                            ' SET32(c->rax,(uint32_t)_p); SET32(c->rdx,(uint32_t)((uint64_t)_p>>32));'
                            ' c->cf=c->of=((int32_t)_p!=_p); }' % v]
                if sz == 2:
                    return ['{ int32_t _p=(int32_t)(int16_t)R16(c->rax)*(int16_t)(%s);'
                            ' SET16(c->rax,_p); SET16(c->rdx,_p>>16);'
                            ' c->cf=c->of=((int16_t)_p!=_p); }' % v]
                return ['{ int16_t _p=(int16_t)(int8_t)R8L(c->rax)*(int8_t)(%s);'
                        ' SET16(c->rax,_p); c->cf=c->of=((int8_t)_p!=_p); }' % v]
            d = ops[0]
            sz = d.size
            cast = {1: 'int8_t', 2: 'int16_t', 4: 'int32_t', 8: 'int64_t'}[sz]
            if len(ops) == 2:
                a, b = self._read_dst(insn, d), self.src_ext(insn, ops[1], sz)
            else:
                a, b = self.src(insn, ops[1]), self.src_ext(insn, ops[2], sz)
            if sz == 8:
                # CF/OF say the full product did not fit in 64 bits, which needs
                # the high half - so this goes through the same helper as the
                # one-operand form rather than approximating the flags away.
                return ['{ uint64_t _hi, _lo = muls64_128((int64_t)(%s), (int64_t)(%s), &_hi);'
                        % (a, b),
                        '  %s' % self.dst_write(insn, d, '_lo'),
                        '  c->cf=c->of=(_hi != (((int64_t)_lo < 0) ? ~(uint64_t)0 : (uint64_t)0)); }']
            return ['{ int64_t _p=(int64_t)(%s)(%s)*(%s)(%s); %s c->cf=c->of=((%s)_p!=_p); }'
                    % (cast, a, cast, b,
                       self.dst_write(insn, d, '(uint64_t)_p'), cast)]

        if m in ('div', 'idiv'):
            s = ops[0]
            sz = s.size
            v = self.src(insn, s)
            sg = (m == 'idiv')
            if sz == 8:
                # The true operation is 128/64 (RDX:RAX). The helpers take the
                # 64/64 fast path when RDX extends RAX and divide 128 bits otherwise.
                if sg:
                    return ['op_idiv64(c, (int64_t)(%s), 0x%Xull);' % (v, ea)]
                return ['op_div64(c, (uint64_t)(%s), 0x%Xull);' % (v, ea)]
            if sz == 4:
                if sg:
                    return ['{ int64_t _n=(int64_t)(((uint64_t)R32(c->rdx)<<32)|R32(c->rax));'
                            ' int32_t _d=(int32_t)(%s);'
                            ' SET32(c->rax,(uint32_t)(_n/_d)); SET32(c->rdx,(uint32_t)(_n%%_d)); }' % v]
                return ['{ uint64_t _n=((uint64_t)R32(c->rdx)<<32)|R32(c->rax);'
                        ' uint32_t _d=(uint32_t)(%s);'
                        ' SET32(c->rax,(uint32_t)(_n/_d)); SET32(c->rdx,(uint32_t)(_n%%_d)); }' % v]
            if sz == 2:
                if sg:
                    return ['{ int32_t _n=(int32_t)(((uint32_t)R16(c->rdx)<<16)|R16(c->rax));'
                            ' int16_t _d=(int16_t)(%s);'
                            ' SET16(c->rax,(uint16_t)(int16_t)(_n/_d));'
                            ' SET16(c->rdx,(uint16_t)(int16_t)(_n%%_d)); }' % v]
                return ['{ uint32_t _n=((uint32_t)R16(c->rdx)<<16)|R16(c->rax);'
                        ' uint16_t _d=(uint16_t)(%s);'
                        ' SET16(c->rax,_n/_d); SET16(c->rdx,_n%%_d); }' % v]
            if sg:
                return ['{ int16_t _n=(int16_t)R16(c->rax); int8_t _d=(int8_t)(%s);'
                        ' SET8L(c->rax,(uint8_t)(int8_t)(_n/_d));'
                        ' SET8H(c->rax,(uint8_t)(int8_t)(_n%%_d)); }' % v]
            return ['{ uint16_t _n=R16(c->rax); uint8_t _d=(uint8_t)(%s);'
                    ' SET8L(c->rax,_n/_d); SET8H(c->rax,_n%%_d); }' % v]

        # ---- string ops ----
        parts = m.split()
        if parts[-1] in STRING_OPS64:
            return self.string_op(insn, parts)

        # ---- control flow ----
        if m == 'jmp':
            t = ops[0]
            if t.type == X86_OP_IMM and t.imm in labels:
                return ['goto L_%012X;' % t.imm]
            if ea in self.jumptables:
                tgts = self.jumptables[ea]
                out = ['{ uint64_t _jt = %s;' % self._jt_load(insn, t)]
                for tv in sorted(set(tgts)):
                    if tv in labels:
                        out.append('  if (_jt == GVA(0x%X)) goto L_%012X;' % (tv, tv))
                    else:
                        out.append('  if (_jt == GVA(0x%X)) { dispatch(c, 0x%Xull); return; }'
                                   % (tv, tv))
                # An arm this walk did not enumerate. Same reasoning as the
                # register-indirect case: try the local labels before giving up
                # to the global dispatcher.
                out.append('  _ind = _jt; goto _ljump; }')
                return out
            if t.type == X86_OP_IMM:
                return ['dispatch(c, 0x%Xull); return;' % t.imm]
            # An indirect jump. MSVC's x64 switch is
            #     lea r11, [rip+table] / mov eax,[r11+rax*4] / add rax,r11 / jmp rax
            # so the target is computed in a REGISTER and is not a literal
            # anywhere in the image - no amount of static analysis of the
            # emitted text will find it, and the arm is usually an address
            # inside this very function, just after a `ret`. Sending it to the
            # global dispatcher fails: the dispatch table holds function
            # entries and cannot enter a body part-way through.
            #
            # So it goes to the local label dispatch instead, which can, and
            # only falls back to the global one for a genuine cross-function
            # tail call. See the _ljump block in lift_function.
            return ['{ _ind = %s; goto _ljump; }' % self._target(insn, t)]

        if m == 'call':
            t = ops[0]
            tgt = self._target(insn, t)
            # c->rip is restored to the RETURN address after the call.
            #
            # Without this the guest PC keeps whatever block the callee last
            # entered, so a fault in the caller is reported against the callee -
            # and for a one-instruction IAT thunk like `jmp [__imp_memset]` that
            # reads as "the crash is in memset", which is both wrong and
            # convincing. One store per call buys a PC that means what it says.
            if t.type == X86_OP_IMM:
                return ['push64(c, 0x%Xull); dispatch(c, %s); c->rip = 0x%Xull;'
                        % (nxt, tgt, nxt)]
            # Resolve the target BEFORE pushing: `call qword ptr [rsp+0x18]`
            # reads its target with the pre-push rsp, and pushing first shifts
            # every rsp-relative operand by 8.
            return ['{ uint64_t _ct = %s; push64(c, 0x%Xull); dispatch(c, _ct); }'
                    ' c->rip = 0x%Xull;' % (tgt, nxt, nxt)]

        if m in ('ret', 'retn'):
            n = (ops[0].imm if ops and ops[0].type == X86_OP_IMM else 0)
            return ['c->rsp += %d; return;' % (8 + n)]
        if m == 'retf':
            return ['/* retf: far frame unwound by the caller */ return;']

        if m.startswith('j'):
            cond = self._cond(m)
            if cond is None:
                return [_todo(ea, m)]
            t = ops[0]
            if t.type == X86_OP_IMM and t.imm in labels:
                return ['if (%s) goto L_%012X;' % (cond, t.imm)]
            if t.type == X86_OP_IMM:
                return ['if (%s) { dispatch(c, 0x%Xull); return; }' % (cond, t.imm)]
            return [_todo(ea, 'jcc %s %s' % (m, insn.op_str))]

        if m in ('loop', 'loope', 'loopz', 'loopne', 'loopnz'):
            t = ops[0]
            extra = ''
            if m in ('loope', 'loopz'):
                extra = ' && c->zf'
            elif m in ('loopne', 'loopnz'):
                extra = ' && !c->zf'
            if t.type == X86_OP_IMM and t.imm in labels:
                return ['c->rcx--; if (c->rcx%s) goto L_%012X;' % (extra, t.imm)]
            return ['c->rcx--; if (c->rcx%s) { dispatch(c, 0x%Xull); return; }'
                    % (extra, t.imm)]

        # ---- no-ops and flag fiddling ----
        if m in ('nop', 'int3', 'hint_nop', 'pause', 'wait', 'fwait', 'endbr64'):
            return ['/* %s */' % m]
        if m == 'cld':
            return ['/* cld */']
        if m == 'std':
            return ['/* std (DF=1 unsupported; string ops assume forward) */']
        if m == 'clc':
            return ['c->cf = 0;']
        if m == 'stc':
            return ['c->cf = 1;']
        if m == 'cmc':
            return ['c->cf = !c->cf;']
        if m == 'cpuid':
            return ['do_cpuid(c);']
        if m == 'xlatb':
            return ['SET8L(c->rax, rd8(c->rbx + R8L(c->rax)));']

        return [_todo(ea, '%s %s' % (m, insn.op_str))]

    def _jt_load(self, insn, op):
        """Read one jump-table entry.

        MSVC's x64 switch tables hold 32-bit RVAs from the image base, not
        absolute pointers - the whole point is to keep the table half the size
        in a binary that can load anywhere. Reading them as absolute addresses
        gives a target near zero, every time.
        """
        return 'GVA((int32_t)rd32(%s))' % self.addr_expr(insn, op)

    def string_op(self, insn, parts):
        """movs/stos/lods/scas/cmps, with or without a rep prefix.

        DF is assumed 0 (forward). The four `std` sites in the measured binary
        are inside data; real code sets DF only around a backwards copy, and if
        one appears the TODO in `std` above is what catches it.
        """
        ea = insn.address
        base = parts[-1]
        pfx = parts[0] if len(parts) > 1 and parts[0] in REP_PREFIXES else None
        width = {'b': 1, 'w': 2, 'd': 4, 'q': 8}.get(base[-1])
        if width is None:
            return [_todo(ea, '%s %s' % (insn.mnemonic, insn.op_str))]
        op = base[:-1]

        rd_ = {1: 'rd8', 2: 'rd16', 4: 'rd32', 8: 'rd64'}[width]
        wr_ = {1: 'wr8', 2: 'wr16', 4: 'wr32', 8: 'wr64'}[width]
        acc = {1: 'R8L(c->rax)', 2: 'R16(c->rax)',
               4: 'R32(c->rax)', 8: 'c->rax'}[width]

        if op == 'movs':
            body = '%s(c->rdi, %s(c->rsi)); c->rsi += %d; c->rdi += %d;' % (
                wr_, rd_, width, width)
        elif op == 'stos':
            body = '%s(c->rdi, %s); c->rdi += %d;' % (wr_, acc, width)
        elif op == 'lods':
            body = '%s c->rsi += %d;' % (
                reg_write({1: 'al', 2: 'ax', 4: 'eax', 8: 'rax'}[width],
                          '%s(c->rsi)' % rd_), width)
        elif op == 'scas':
            body = 'flags_sub(c, %s, %s(c->rdi), %d); c->rdi += %d;' % (
                acc, rd_, width, width)
        elif op == 'cmps':
            body = 'flags_sub(c, %s(c->rsi), %s(c->rdi), %d); c->rsi += %d; c->rdi += %d;' % (
                rd_, rd_, width, width, width)
        else:
            return [_todo(ea, '%s %s' % (insn.mnemonic, insn.op_str))]

        if not pfx:
            return [body]

        # repe/repne additionally stop when ZF says so, and only the compare
        # forms set ZF - a `rep stos` with repe spelled on it is still just a
        # count loop.
        if pfx in ('repe', 'repz') and op in ('scas', 'cmps'):
            return ['while (c->rcx) { c->rcx--; %s if (!c->zf) break; }' % body]
        if pfx in ('repne', 'repnz') and op in ('scas', 'cmps'):
            return ['while (c->rcx) { c->rcx--; %s if (c->zf) break; }' % body]
        return ['while (c->rcx) { c->rcx--; %s }' % body]

    # ---- function-level ---------------------------------------------------
    def resolve_jumptable(self, table_va, count=256):
        """Walk an x64 switch table of 32-bit image-relative offsets."""
        targets = []
        if not self.read_va:
            return targets
        for i in range(count):
            try:
                raw = self.read_va(table_va + 4 * i, 4)
            except Exception:
                break
            off = int.from_bytes(raw, 'little', signed=True)
            t = (self.image_lo + off) & 0xFFFFFFFFFFFFFFFF
            if self.in_image(t):
                targets.append(t)
            else:
                break
        return targets

    eh_funcs = frozenset()

    def lift_function(self, code, start, name=None):
        self.jumptables = {}
        insns = list(self.md.disasm(code, start))
        end = start + len(code)

        # An extent that ends mid-instruction: read the few extra bytes that
        # finish it, so the fall-through address is a real instruction boundary
        # rather than the middle of one.
        if insns and self.read_va:
            tail = insns[-1].address + insns[-1].size
            if tail < end:
                try:
                    extra = self.read_va(tail, (end - tail) + 15)
                except Exception:
                    extra = b''
                for ins in self.md.disasm(extra, tail):
                    if ins.address >= end:
                        break
                    insns.append(ins)
                if insns:
                    end = max(end, insns[-1].address + insns[-1].size)

        self.func_start, self.func_end = start, end
        insn_addrs = set(i.address for i in insns)
        labels = set()
        for ins in insns:
            mn = ins.mnemonic
            if mn.startswith('j') or mn.startswith('loop'):
                for op in ins.operands:
                    if op.type == X86_OP_IMM and op.imm in insn_addrs:
                        labels.add(op.imm)
                    elif op.type == X86_OP_MEM and mn == 'jmp':
                        # `jmp [rax*4 + table]`, the x64 switch shape. The
                        # scaled index is what tells it apart from an IAT
                        # thunk (`jmp [__imp_X]`, of which a PE has hundreds);
                        # walking the import table as a jump table would invent
                        # thousands of branch targets out of hint RVAs.
                        if op.mem.index and op.mem.scale == 4:
                            if op.mem.base == X86_REG_RIP:
                                tbl = ins.address + ins.size + op.mem.disp
                            else:
                                tbl = op.mem.disp
                            if self.in_image(tbl):
                                tg = self.resolve_jumptable(tbl)
                                if tg:
                                    self.jumptables[ins.address] = tg
                                    labels.update(t for t in tg if t in insn_addrs)

        # An indirect jump can compute ANY instruction in this function as its
        # target - a switch arm is often the instruction right after a `ret`,
        # which is a leader no branch points at - so when one is present every
        # instruction needs a label for the local dispatch below to reach. The
        # labels are all referenced by that switch, so none is unreferenced.
        has_indirect = any(
            i.mnemonic == 'jmp' and i.operands and i.operands[0].type != X86_OP_IMM
            for i in insns)

        # A function the original built with a try/catch needs the same
        # local dispatch, for the same reason: a catch resumes at a
        # continuation address the handler funclet picks at run time, which
        # is an indirect jump into the middle of this body by another name.
        # See runtime eh64.c - without the landing pad a guest throw has
        # nowhere to land, and a failure the game would have swallowed
        # kills the process instead.
        has_eh = start in self.eh_funcs
        if has_indirect or has_eh:
            labels = set(insn_addrs)

        fname = name or ('L_%012X' % start)
        out = ['void %s(CPU *c)' % fname, '{']
        # The entry is a block leader too, and it is not always in `labels`.
        out.append('    c->rip = 0x%Xull;' % start)
        if has_indirect or has_eh:
            out.append('    uint64_t _ind = 0;')
        if has_eh:
            out.append('    ES3_EH_ENTER(0x%Xull);' % start)
        for ins in insns:
            if ins.address in labels:
                out.append('L_%012X:' % ins.address)
                # The guest PC, maintained at basic-block granularity.
                #
                # A fault in generated C reports a HOST address, and there is no
                # way back from that to the guest instruction - the lifted body
                # has no relation to the original layout. One store per block
                # gives the fault handler a guest address to name, locating a
                # crash to within a few instructions instead of within a
                # function that may be two thousand bytes long. Per instruction
                # would be exact and cost far more; per block is free next to
                # the dispatch it already went through.
                out.append('    c->rip = 0x%Xull;' % ins.address)
            # Per instruction, not per function. A single operand the lifter
            # cannot express - a segment-register move, capstone's `riz`
            # pseudo-index, a 1-byte gs: access - is data that the extent
            # walked into, and there is a lot of it: constant pools and jump
            # tables sit inside functions. Letting that raise loses the whole
            # body, including the several-thousand-byte real function wrapped
            # around it. A TODO costs one instruction and keeps the rest.
            try:
                lines = self.translate(ins, labels)
            except Exception as e:
                lines = [_todo(ins.address, '%s %s [%s]'
                               % (ins.mnemonic, ins.op_str, type(e).__name__))]
            for line in lines:
                out.append('    %-60s /* %012X: %s %s */'
                           % (line, ins.address, ins.mnemonic, ins.op_str))

        # A body whose last instruction is not a transfer falls THROUGH into
        # whatever follows, and on x86 that is a real control transfer. Returning
        # instead would skip the callee's `ret` and leave rsp eight bytes low,
        # so the caller resumes reading its own frame one slot out - nothing
        # faults and every value after it is wrong.
        last = insns[-1].mnemonic.split()[-1] if insns else None
        if last not in ('ret', 'retn', 'retf', 'jmp', 'iret', 'iretd', 'iretq', 'hlt'):
            nxt = insns[-1].address + insns[-1].size if insns else end
            out.append('    /* extent ends mid-function: fall through */')
            out.append('    dispatch(c, 0x%Xull); return;' % nxt)

        if has_indirect or has_eh:
            # The local label dispatch. A computed target inside this function
            # becomes a goto; anything else is a real cross-function tail call
            # and goes to the global dispatcher, which is also what catches a
            # jump through an IAT slot.
            out.append('  _ljump:')
            out.append('    switch (_ind) {')
            for a in sorted(labels):
                out.append('      case 0x%Xull: goto L_%012X;' % (a, a))
            out.append('      default: dispatch_jmp(c, _ind); return;')
            out.append('    }')

        out.append('}')
        if has_eh:
            out = [ln.replace('return;', 'ES3_EH_LEAVE(); return;')
                   for ln in out]
        return '\n'.join(out)


# ---- PE plumbing -----------------------------------------------------------
LOCK_NATIVE = frozenset({'xadd', 'cmpxchg', 'xchg', 'cmpxchg8b', 'cmpxchg16b'})


def _split_call(text, start):
    """Arguments of the call whose '(' is at text[start], and the index after ')'."""
    depth, args, cur = 0, [], start + 1
    for i in range(start, len(text)):
        ch = text[i]
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth == 0:
                args.append(text[cur:i].strip())
                return args, i + 1
        elif ch == ',' and depth == 1:
            args.append(text[cur:i].strip())
            cur = i + 1
    raise NotImplementedError('unbalanced: ' + text)


def _lock_rmw(line, insn):
    """`wrN(A, f(rdN(A)))` -> a compare-and-swap loop on A. Lines that do not
    touch memory pass through; any other shape is refused rather than lifted
    as a plain, non-atomic read-modify-write."""
    import re
    s = line.strip()
    m = re.match(r'wr(8|16|32|64)\(', s)
    if not m:
        if re.search(r'\bwr(8|16|32|64)\(', s):
            raise NotImplementedError('lock %s: unsupported shape' % insn.op_str)
        return line
    w = m.group(1)
    args, end = _split_call(s, m.end() - 1)
    if len(args) != 2 or s[end:].strip() != ';':
        raise NotImplementedError('lock %s: unsupported shape' % insn.op_str)
    addr, val = args
    rd = 'rd%s(%s)' % (w, addr)
    if rd not in val:
        raise NotImplementedError('lock %s: no read of the destination' % insn.op_str)
    val = val.replace(rd, '_lo')
    return ('{ uint64_t _la = %s; uint%s_t _lo, _ln; do { _lo = rd%s(_la); _ln = (uint%s_t)(%s); }'
            ' while (atomic_cmpxchg%s(_la, _lo, _ln) != _lo); }' % (addr, w, w, w, val, w))


def load_bounds(path):
    """Read an IDA/Ghidra export: `0xADDR  size  name` per line."""
    bounds = {}
    with open(path) as f:
        for line in f:
            if line.startswith('#'):
                continue
            parts = line.split()
            if len(parts) >= 3 and parts[0].startswith('0x'):
                bounds[int(parts[0], 16)] = (int(parts[1], 16), parts[2])
    return bounds


def _pe_sections(data):
    import struct
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    nsec = struct.unpack_from('<H', data, pe + 6)[0]
    optsz = struct.unpack_from('<H', data, pe + 20)[0]
    magic = struct.unpack_from('<H', data, pe + 24)[0]
    if magic != 0x20b:
        raise SystemExit('not a PE32+ (x86-64) image: optional header magic %#x' % magic)
    base = struct.unpack_from('<Q', data, pe + 24 + 24)[0]
    size_of_image = struct.unpack_from('<I', data, pe + 24 + 56)[0]
    secs = []
    off = pe + 24 + optsz
    for i in range(nsec):
        n, vs, va, rs, ra = struct.unpack_from('<8sIIII', data, off + i * 40)
        secs.append((n.rstrip(b'\0').decode(), va, vs, ra, rs))
    return base, size_of_image, secs


def selftest():
    """Lift a hand-assembled function and check the parts that x64 gets wrong.

    Every assertion here is a bug this lifter can plausibly have: the
    zero-extension rule, the RIP anchor, movsxd's signedness, and the shufps
    lane split. A round-trip that merely produces C would pass while being
    wrong about all four.
    """
    lf = Lifter(image_size=0x1000000, image_base=0x140000000)

    #   mov eax, ecx          ; 32-bit write must ZERO the high half
    #   mov rdx, [rip+0x10]   ; RIP anchor is the NEXT instruction
    #   movsxd rax, ecx       ; sign extend, not zero extend
    #   shufps xmm0, xmm1, 0x1B
    #   ret
    code = bytes([
        0x89, 0xC8,                          # mov eax, ecx
        0x48, 0x8B, 0x15, 0x10, 0x00, 0x00, 0x00,   # mov rdx, [rip+0x10]
        0x48, 0x63, 0xC1,                    # movsxd rax, ecx
        0x0F, 0xC6, 0xC1, 0x1B,              # shufps xmm0, xmm1, 0x1B
        0xC3,                                # ret
    ])
    base = 0x140001000
    out = lf.lift_function(code, base)

    assert 'SET32(c->rax' in out, 'mov eax,ecx must use SET32 (zero-extending)'
    assert 'SET64(c->rax, R32' not in out, 'mov eax,ecx must not write 64 bits raw'

    # The rdx load is at 0x140001002 and is 7 bytes, so it ends at 0x140001009;
    # +0x10 makes 0x140001019. An anchor at the START of the instruction would
    # give 0x140001012 - in image, plausible, and the wrong global.
    assert 'GVA(0x140001019)' in out, 'RIP-relative anchor is wrong: %s' % (
        [l for l in out.splitlines() if 'rd64' in l])

    assert '(int64_t)(int32_t)' in out, 'movsxd must sign-extend'

    # shufps 0x1B = 00 01 10 11 -> lanes 3,2 from dst and 1,0 from src.
    assert '_d.u32[3]' in out and '_s.u32[0]' in out, \
        'shufps must take low lanes from dst and high lanes from src'

    # Flags and sizes
    lf2 = Lifter(image_size=0x1000, image_base=0x140000000)
    #   add rax, -1   (48 83 C0 FF) - imm8 sign extended
    out2 = lf2.lift_function(bytes([0x48, 0x83, 0xC0, 0xFF, 0xC3]), 0x140000000)
    assert 'flags_add' in out2 and ', 8)' in out2, 'add rax must be an 8-byte op'

    # push/pop are 64-bit
    out3 = lf2.lift_function(bytes([0x50, 0x58, 0xC3]), 0x140000000)
    assert 'push64' in out3 and 'pop64' in out3

    # A 32-bit register source read must truncate, not read the whole 64.
    assert 'R32(c->rcx)' in out, 'mov eax,ecx must read ecx as 32 bits'

    print('lift64_cpu selftest: ok')


def main():
    global IMAGE_BASE
    if '--selftest' in sys.argv:
        selftest()
        return
    if len(sys.argv) < 4:
        print(__doc__)
        raise SystemExit(2)

    pe_path, funcs_path, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
    want = [int(a, 16) for a in sys.argv[4:]]

    data = open(pe_path, 'rb').read()
    base, size_of_image, secs = _pe_sections(data)
    IMAGE_BASE = base

    def read_va(va, n):
        for (nm, vsa, vs, ra, rs) in secs:
            lo = base + vsa
            if lo <= va < lo + max(vs, rs):
                off = ra + (va - lo)
                return data[off:off + n]
        raise KeyError('va %#x not mapped' % va)

    lf = Lifter(image_size=size_of_image, read_va=read_va, image_base=base)
    bounds = load_bounds(funcs_path)
    todo = want or sorted(bounds)

    bodies = []
    errs = 0
    for va in todo:
        if va not in bounds:
            continue
        size, name = bounds[va]
        try:
            bodies.append(lf.lift_function(read_va(va, size), va))
        except Exception as e:
            errs += 1
            bodies.append('/* ERROR %s at %#x: %s */\nvoid L_%012X(CPU *c) { RECOMP_TODO(%#x, "lift error"); }'
                          % (name, va, e, va, va))

    with open(out_path, 'w') as f:
        f.write('/* generated by lift64_cpu.py - do not edit */\n')
        f.write('#include "cpu64.h"\n\n')
        f.write('\n\n'.join(bodies))
        f.write('\n')
    print('[lift64] %d functions, %d errors -> %s' % (len(bodies), errs, out_path))


if __name__ == '__main__':
    main()
