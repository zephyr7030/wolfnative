"""Register-passing calls between lifted functions (used by lift64.py).

The lifter's functions work on a CPU record.  Passing everything a call needs
through that record costs a store and a load per register at every call and
return.  This pass gives lifted functions a host signature instead:

    uint64_t L_x(CPU *gc, uint64_t sp, uint64_t cx, uint64_t dx, uint64_t r8, uint64_t r9)

rsp and the four argument registers of the Win64 ABI arrive in host registers
and rax comes back in one.  Everything else still travels in the record, but
only where somebody needs it.

What a caller may assume after a call is not taken from the ABI alone: it is
proved from the lifted code, function by function, and anything not proved
keeps the old behaviour (store at return, reload after the call).

  W(f)   fields f, or anything it calls, may write (lift64.callee_writes)
  LI(f)  volatile registers f may read before writing them
  N(f)   volatile registers a caller of f reads after f has written them
         (outside the ABI; f then writes them back at return)
  V(f)   every return of f, and of every function chunk it jumps to, has rsp
         back at its entry value and every nonvolatile register restored.
         Shown by following the entry values through moves, pushes and stack
         slots (stack_check).  A caller of f keeps rsp and the nonvolatile
         registers in its own host registers across the call.

  KEEP   functions that may return with rax as they found it.  Compilers leave
         a return value in rax across a call they know does not touch it
         (__security_check_cookie), so where somebody reads rax afterwards
         (WANT) it is passed in like an argument.

  RN(f)  nonvolatile registers whose entry value f, or a function it calls,
         uses for more than saving and restoring it
  CLEAN  functions of V that nobody enters in the middle of a frame.  They do
         not put their own nonvolatile registers into the record before a call
         unless the callee needs them (RN), so the record keeps the values of
         an outer function.  Callees save and restore those instead, which is
         all the same to them, and a virtual unwind that ends in that outer
         function (one with a landing frame, which works on the record) finds
         its values on the stack.  The exception is a frame pointer (FR, from
         the unwind data): the unwinder computes with it on the way.

Indirect calls through memory (virtual calls, imports) assume the ABI: the
compiler that produced the caller could not know more either.  Those through a
register or a variable also pass rax, r10 and r11 if any function whose address
is taken reads them (IR).

The stages parse the text of the generated units, which is the code that runs,
and are spread over processes by unit."""
import functools
import os
import pickle
import re
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

GPR = ("rax", "rcx", "rdx", "rbx", "rsp", "rbp", "rsi", "rdi", *[f"r{i}" for i in range(8, 16)])
IDX = {r: i for i, r in enumerate(GPR)}
VOL = ("rax", "rcx", "rdx", "r8", "r9", "r10", "r11")
ARGS = ("rcx", "rdx", "r8", "r9")
NONVOL = ("rbx", "rbp", "rsi", "rdi", "r12", "r13", "r14", "r15")
VBIT = {r: 1 << IDX[r] for r in GPR}
VOLM = sum(VBIT[r] for r in VOL)
ARGM = sum(VBIT[r] for r in ARGS)
NVM = sum(VBIT[r] for r in NONVOL)
GPM = (1 << 16) - 1
RAX, RSP = VBIT["rax"], VBIT["rsp"]
R1011 = VBIT["r10"] | VBIT["r11"]
PARAM = {"rcx": "a_cx", "rdx": "a_dx", "r8": "a_r8", "r9": "a_r9"}

FN = re.compile(r"^void (L_\w+)\(CPU \*X2_RESTRICT c\)\n\{\n(.*?)^\}\n", re.S | re.M)
LINE = re.compile(r"^(.*?)\s*/\* ([0-9A-F]{12}): (.*?) \*/$")
LABEL = re.compile(r"^L_([0-9A-F]+):$")
GOTO = re.compile(r"\bgoto (?:L_([0-9A-F]+)|(_ljump));")
SITE = re.compile(r"\b(?:X2_SYNC\(0x([0-9A-F]+)\) )?(X2_DIRECT|dispatch|dispatch_jmp)\(")
REG = re.compile(r"\bc->(\w+)\b")
DEST = re.compile(r"\bSET\w+\(c->(\w+),")
KILL = re.compile(r"\bSET(64|32|16|8L|8H)\(c->(\w+),")
ASSIGN = re.compile(r"\bc->(\w+)\s*=(?!=)")
CONTROL = re.compile(r"\b(?:if|for|while|switch|goto)\b")
PART = re.compile(r"\bR(16|8L|8H)\(c->(\w+)\)")
HELPER = re.compile(r"\b(\w+)\((?:0x[0-9A-Fa-f]+u, )?c[,)]")
TAIL = re.compile(r";\s*(?:X2_RET\(0x[0-9A-F]+\) )?return;")
_G = {}                         # what a worker process was given
INDIRECT = "*"                  # an ordinary one (ordinary_call)
INDIRECT_REG = "*r"             # through a register or a variable, which assembly code uses with
                                # conventions of its own (and Control Flow Guard passes rax to)
_CALL_MEM = re.compile(r"^(?:\w+ )?(?:call|jmp) qword ptr \[(?!rip\b)\w+")
_CALL_SLOT = re.compile(r"_(?:ct|t) = rd64n?\(GVA\(0x([0-9A-F]+)\)\)")


def ordinary_call(asm, text):
    """Whether an indirect call or jump goes through a pointer in memory or an import."""
    m = _CALL_SLOT.search(text)
    return bool(_CALL_MEM.match(asm)) or m is not None and int(m.group(1), 16) in _G.get("imports", ())
DIRECT_CONST = re.compile(r"\bdispatch\(c, 0x([0-9A-Fa-f]+)ull\)")
NOT_HELPERS = {"dispatch", "dispatch_jmp", "x2_bad_tail_jump", "X2_DIRECT"}
# int3, ud2 and int 29h (fail fast) stand behind calls that do not return.
NO_FALL = {"jmp", "ret", "retn", "retf", "iret", "iretd", "iretq", "hlt", "int3", "ud2", "int"}


def _lift():
    import lift64
    return lift64


@functools.lru_cache(maxsize=None)
def helper_masks(name):
    """(registers a cpu64.h helper touches, as a mask)."""
    if name in NOT_HELPERS:
        return 0
    fields = _lift().helper_fields().get(name)
    if fields is None:
        return 0
    return sum(VBIT[f] for f in fields if f in VBIT)


# ------------------------------------------------------------------- parsing
class Ins:
    __slots__ = ("addr", "asm", "text", "label", "use", "kill", "write", "goto", "ljump", "site", "tails", "switch", "ret", "fall")


def both(m):
    return m | m << 16 | m << 32


def whole(m):
    return (m | m >> 16 | m >> 32) & GPM


def part(size, m):
    return {"8L": m, "8H": m << 16, "16": m | m << 16}.get(size, both(m))


CPUID = tuple(VBIT[r] for r in ("rax", "rbx", "rcx", "rdx"))


@functools.lru_cache(maxsize=200000)
def _effects(shape, asm):
    """use / kill / write masks of one instruction's C text.  In use and kill a
    register has three bits: bits 0-7 of it, 8-15 (16 places up) and the rest."""
    mn, _, ops = asm.partition(" ")
    if mn == "cpuid":
        return both(CPUID[0] | CPUID[2]), both(sum(CPUID)), sum(CPUID)
    use = write = kill = 0
    dests = 0
    for r in DEST.findall(shape):
        dests |= VBIT.get(r, 0)
    write |= dests
    counts, low = {}, {}
    for r in REG.findall(shape):
        if r in VBIT:
            counts[r] = counts.get(r, 0) + 1
    for size, r in PART.findall(shape):
        low[r] = low.get(r, 0) + 1
        use |= part(size, VBIT.get(r, 0))
    for r in DEST.findall(shape) + ASSIGN.findall(shape):
        if r in counts:
            counts[r] -= 1
    for r, n in counts.items():
        if n > low.get(r, 0):
            use |= both(VBIT[r])
    for rx in _lift()._FIELD_WRITE_RES:
        for f, _n in rx.findall(shape):
            write |= VBIT.get(f, 0)
    for h in HELPER.findall(shape):
        m = helper_masks(h)
        use |= both(m)
        write |= m
    if not CONTROL.search(shape):       # everything in it happens
        for size, r in KILL.findall(shape):
            if r in VBIT:
                kill |= part(size, VBIT[r])
        for r in ASSIGN.findall(shape):
            if r in VBIT:
                kill |= both(VBIT[r])
    if mn in ("xor", "sub", "sbb", "or", "and") and dests:
        a, _, b = ops.partition(", ")
        if a == b and mn[0] in "xs" or mn == "or" and re.match(r"(0xf{2,16}|-1)$", b) and dests & whole(kill) \
                or mn == "and" and b == "0":
            use &= ~both(dests)         # the result does not depend on the register
    return use, kill, write


def parse(body):
    """Instructions of one function body, in order."""
    out, by, labels = [], {}, set()
    cur = None
    tail_text = []
    for line in body.split("\n"):
        m = LABEL.match(line)
        if m:
            labels.add(int(m.group(1), 16))
            continue
        m = LINE.match(line)
        if m is None or m.group(3).startswith("extent ends"):
            if out:
                tail_text.append(line)
            continue
        a = int(m.group(2), 16)
        if cur is None or cur.addr != a:
            cur = Ins()
            cur.addr, cur.asm, cur.text = a, m.group(3), m.group(1).strip()
            out.append(cur)
            by.setdefault(a, len(out) - 1)
        else:
            cur.text += "\n" + m.group(1).strip()
    for ins in out:
        t = ins.text
        ins.label = ins.addr in labels
        ins.goto, ins.ljump = [], False
        for g, lj in GOTO.findall(t):
            if lj:
                ins.ljump = True
            else:
                ins.goto.append(int(g, 16))
        ins.site, ins.tails = None, []          # the call in it; the exits that leave for good
        ins.switch = "  switch (" in t or "\nswitch (" in t
        for m in SITE.finditer(t):
            e = _lift()._close(t, m.end())
            args = t[m.end():e - 1]
            tgt = args.split(",")[0].strip() if m.group(2) == "X2_DIRECT" else None
            const = re.match(r"c, 0x[0-9A-Fa-f]+ull$", args) is not None
            if TAIL.match(t[e:]):
                if not (ins.switch and tgt is None and not const):     # a switch's default is never taken
                    ins.tails.append((tgt, INDIRECT if ordinary_call(ins.asm, t) else INDIRECT_REG, const))
            else:
                ins.site = tgt or (INDIRECT if ordinary_call(ins.asm, t) else INDIRECT_REG)
        ins.use, ins.kill, ins.write = _effects(t, ins.asm)
        mn = ins.asm.split(" ")
        mn = mn[1] if mn[0] in ("bnd", "rep", "repz", "repnz", "repne", "lock", "notrack") and len(mn) > 1 else mn[0]
        ins.ret = mn in ("ret", "retn", "retf", "iretq", "iretd", "iret")
        ins.fall = mn not in NO_FALL
    ft = None                       # the function the text falls into after its last instruction
    ljump_exit = False
    for line in tail_text:
        if "_ljump:" in line:
            ljump_exit = True
        m = SITE.search(line)
        if m and not ljump_exit:
            e = _lift()._close(line, m.end())
            args = line[m.end():e - 1]
            ft = (args.split(",")[0].strip() if m.group(2) == "X2_DIRECT" else None, False, True)
    return out, by, ft, ljump_exit


def reachable_text(body):
    """The text of the instructions that can run.  A catalogue entry may end
    in padding or in a table after the last return; what the generator emits
    behind that (a fall through into the next function) is not a call."""
    insns, by, ft, ljump = parse(body)
    if ljump or not insns:
        return body
    seen, work = {0}, [0]
    while work:
        k = work.pop()
        if k == len(insns):
            continue
        ins = insns[k]
        nxt = [by[a] for a in ins.goto if a in by]
        if ins.fall:
            nxt.append(k + 1)
        for j in nxt:
            if j not in seen:
                seen.add(j)
                work.append(j)
    text = "\n".join(insns[k].text for k in sorted(seen) if k < len(insns))
    if len(insns) in seen and ft:
        text += "\n" + ("X2_DIRECT(%s, 0ull);" % ft[0] if ft[0] else "dispatch(c, 0ull);")
    return text


# ------------------------------------------------ volatile registers (R, P, G)
SAVE = re.compile(r"^(?:push (r\w+)|mov qword ptr \[rsp[^\]]*\], (r\w+))$")
HOME = re.compile(r"^mov qword ptr \[(?:rsp|rax|r11) \+ (0x[0-9a-f]+|8)\], (rcx|rdx|r8|r9)$")
HOME_SLOT = {"rcx": 8, "rdx": 16, "r8": 24, "r9": 32}


def home_stores(insns):
    """Indexes of the prologue's stores of the argument registers to their home
    slots.  A function taking variable arguments stores all four whether they
    were passed or not, so such a store does not show that they were."""
    out = set()
    for k, ins in enumerate(insns[:16]):
        m = HOME.match(ins.asm.strip())
        if m and int(m.group(1), 0) == HOME_SLOT[m.group(2)]:
            out.add(k)
        if ins.write & RSP or ins.label and k:
            break
    return out


def volatile_flow(insns, by, ft, w):
    """One pass over a function with W known.  Returns
    reads: volatile registers read while they may still hold the entry value;
    passes {callee: mask}: entry values that may reach a call or jump to it
      ("*", "*r": an indirect one, "?" one whose convention is unknown);
    after {callee: mask}: registers read after a direct call wrote them;
    after_ind: the same for indirect calls (outside the ABI; reported)."""
    n = len(insns)
    ent = [0] * n                   # entry values that may be present
    gar = [None] * n                # register -> set of callees whose leftovers may be there
    if not n:
        return 0, {}, {}, 0, [], {}, 0, 0, both(VOLM)
    ent[0] = both(VOLM)
    seen = [False] * n
    seen[0] = True
    work = [0]
    reads, passes, after, after_ind = 0, {}, {}, 0
    used, saved, homes, kept = 0, 0, home_stores(insns), 0

    def passed(key, e):
        passes[key] = passes.get(key, 0) | e

    def flow(j, e, g):
        ch = not seen[j]
        seen[j] = True
        if e & ~ent[j]:
            ent[j] |= e
            ch = True
        if g:
            t = gar[j]
            if t is None:
                gar[j] = g
                ch = True
            elif t is not g and not g <= t:
                gar[j] = t | g
                ch = True
        if ch:
            work.append(j)
    while work:
        k = work.pop()
        ins = insns[k]
        e, g = ent[k], gar[k]
        if ins.kill:
            e &= ~ins.kill
            if g:
                g = frozenset((x[0] & ~ins.kill, x[1]) for x in g if x[0] & ~ins.kill) or None
        if ins.site:
            tgt = ins.site
            wm = both(w.get(tgt, VOLM))
            e &= ~wm
            g = frozenset(x for x in g if not x[0] & wm) if g else frozenset()
            g = (g | frozenset((both(VBIT[r]), tgt) for r in VOL if wm & VBIT[r])) or None
        for a in ins.goto:
            j = by.get(a)
            if j is not None:
                flow(j, e, g)
        if ins.ljump:
            passed("?", e)
        if ins.fall and k + 1 < n:
            flow(k + 1, e, g)
        elif ins.fall and ft:
            passed(ft[0] or "?", e)
    late = []                       # (callee, register mask, next direct callee)
    through = {}                    # callee -> registers whose leftovers may be there at return
    for k, ins in enumerate(insns):
        if not seen[k]:
            continue
        reads |= ins.use & ent[k]
        if k not in homes:
            m = SAVE.match(ins.asm.strip())
            if m:
                saved |= ins.use & ent[k] & both(VBIT[m.group(1) or m.group(2)])
            else:
                used |= ins.use & ent[k]
        g = gar[k]
        if g and ins.use:
            for bit, who in g:
                if bit & ins.use:
                    if who in (INDIRECT, INDIRECT_REG):
                        after_ind |= whole(bit)
                    else:
                        after[who] = after.get(who, 0) | whole(bit)
        for tgt in ([ins.site] if ins.site else []) + [t[0] or ("?" if t[2] else t[1]) for t in ins.tails]:
            passed(tgt, ent[k] & ~ins.kill)
            if g and tgt[0] not in "?*":
                late += [(who, bit, tgt) for bit, who in g if who[0] != "*"]
        if ins.ret:
            kept |= ent[k]
        if ins.ret or ins.tails or ins.ljump or k + 1 == n:
            for bit, who in g or ():
                through[who] = through.get(who, 0) | whole(bit)
            if ins.site:
                through[ins.site] = VOLM
            for t in ins.tails:
                if t[0]:
                    through[t[0]] = VOLM
    if ft and ft[0]:
        through[ft[0]] = VOLM
    return whole(reads) & VOLM, passes, after, after_ind, late, through, used & both(VOLM), saved & both(VOLM), kept


# --------------------------------------------------- stack and saved registers
_SUB = {}
for _i, _names in enumerate((("eax", "ax", "al", "ah"), ("ecx", "cx", "cl", "ch"), ("edx", "dx", "dl", "dh"),
                             ("ebx", "bx", "bl", "bh"), ("esp", "sp", "spl"), ("ebp", "bp", "bpl"),
                             ("esi", "si", "sil"), ("edi", "di", "dil"))):
    for _n in _names:
        _SUB[_n] = _i
_SIZE = {"byte": 1, "word": 2, "dword": 4, "qword": 8, "xword": 10, "tbyte": 10, "xmmword": 16, "ymmword": 32, "fword": 6, "oword": 16}
_MEM = re.compile(r"^(?:(\w+) ptr )?(?:(\w+):)?\[(.*)\]$")


@functools.lru_cache(maxsize=200000)
def operand(s):
    """('r', index, size) | ('i', value) | ('m', size, base, index?, disp) | ('x',)"""
    if s in IDX:
        return "r", IDX[s], 8
    if s in _SUB:
        return "r", _SUB[s], 4 if s[0] == "e" else 1
    if re.match(r"r\d+[dwb]$", s):
        return "r", int(s[1:-1]), 4 if s[-1] == "d" else 1
    m = _MEM.match(s)
    if m:
        base, index, disp = None, False, 0
        for sign, term in re.findall(r"([+-]?)\s*([^\s+-]+)", m.group(3)):
            if re.match(r"(0x[0-9a-f]+|\d+)$", term):
                disp += int(term, 0) * (-1 if sign == "-" else 1)
            elif "*" in term:
                index = True
            elif base is None:
                base = IDX.get(term, -1)
            else:
                index = True
        if m.group(2):
            base = -1
        return "m", _SIZE.get(m.group(1) or "", 0), base, index, disp
    if re.match(r"-?(0x[0-9a-f]+|\d+)$", s):
        return "i", int(s, 0)
    return ("x",)


@functools.lru_cache(maxsize=200000)
def decode(asm):
    mn, _, ops = asm.partition(" ")
    while mn in ("lock", "bnd", "notrack", "rep", "repz", "repne", "repnz"):
        mn, _, ops = ops.partition(" ")
    return mn, tuple(operand(o) for o in ops.split(", ")) if ops else ()


STD = (tuple(("S", 0) if i == 4 else ("E", i) for i in range(16)), frozenset())
_NOWRITE = {"cmp", "test", "push", "call", "jmp", "ucomiss", "comiss", "ucomisd", "comisd", "bt", "ptest", "nop", "prefetchnta"}


def standard(state):
    regs = state[0]
    return regs[4] == ("S", 0) and all(regs[IDX[r]] == ("E", IDX[r]) for r in NONVOL)


def step(regs, slots, ins, w):
    """State after one instruction; regs is a list (changed), slots a dict (changed)."""
    mn, ops = decode(ins.asm)

    def where(o):                   # stack offset of a memory operand
        if o[0] == "m" and o[2] is not None and o[2] >= 0 and not o[3]:
            b = regs[o[2]]
            if b and b[0] == "S":
                return b[1] + o[4]
        return None

    def clobber(a, size):
        for off in [x for x in slots if x < a + size and x + 8 > a]:
            del slots[off]
    new = None                      # (register, value)
    if mn == "mov" and len(ops) == 2:
        d, s = ops
        if d[0] == "r" and d[2] == 8:
            if s[0] == "r" and s[2] == 8:
                new = d[1], regs[s[1]]
            elif s[0] == "i":
                new = d[1], ("C", s[1])
            elif s[0] == "m":
                a = where(s)
                new = d[1], slots.get(a) if a is not None else None
        elif d[0] == "r" and d[2] == 4 and s[0] == "i":
            new = d[1], ("C", s[1] & 0xFFFFFFFF)
        elif d[0] == "m":
            a = where(d)
            if a is not None:
                clobber(a, d[1] or 32)
                if d[1] == 8 and s[0] == "r" and regs[s[1]] is not None:
                    slots[a] = regs[s[1]]
    elif mn == "push":
        b = regs[4]
        v = regs[ops[0][1]] if ops[0][0] == "r" else None
        if b and b[0] == "S":
            regs[4] = b = ("S", b[1] - 8)
            clobber(b[1], 8)
            if v is not None:
                slots[b[1]] = v
        else:
            regs[4] = None
        return
    elif mn == "pop":
        b = regs[4]
        v = None
        if b and b[0] == "S":
            v = slots.get(b[1])
            regs[4] = ("S", b[1] + 8)
        else:
            regs[4] = None
        if ops[0][0] == "r":
            regs[ops[0][1]] = v if ops[0][2] == 8 else None
        return
    elif mn == "lea" and len(ops) == 2 and ops[0][2] == 8:
        a = where(ops[1])
        new = ops[0][1], ("S", a) if a is not None else None
    elif mn in ("add", "sub") and len(ops) == 2 and ops[0][0] == "r" and ops[0][2] == 8:
        d, s = ops
        k = s[1] if s[0] == "i" else regs[s[1]][1] if s[0] == "r" and regs[s[1]] and regs[s[1]][0] == "C" else None
        b = regs[d[1]]
        new = d[1], (b[0], b[1] + (k if mn == "add" else -k)) if k is not None and b and b[0] in "SC" else None
    elif mn == "leave":
        b = regs[5]
        ok = b and b[0] == "S"
        v = slots.get(b[1]) if ok else None
        regs[4] = ("S", b[1] + 8) if ok else None
        regs[5] = v
        return
    elif mn == "call":
        wm = w.get(ins.site, VOLM)
        for r in VOL:
            if wm & VBIT[r]:
                regs[IDX[r]] = None
        b = regs[4]
        if b and b[0] == "S":       # the callee owns its return slot and home space
            clobber(b[1] - 8, 40)
        return
    elif ops and ops[0][0] == "m" and mn not in _NOWRITE:
        a = where(ops[0])
        if a is not None:
            clobber(a, ops[0][1] or 64)
    for r in range(16):
        if ins.write >> r & 1:
            regs[r] = None
    if new:
        regs[new[0]] = new[1]


def stack_check(insns, by, ft, state, w, states=None):
    """Follow one function from an entry state.  Returns (every return is
    standard, [(tail target, state)] for the jumps that leave in a state other
    than the standard one, {tail targets left in the standard state})."""
    n = len(insns)
    if not n:                       # nothing but a fall through
        if not ft or not ft[0]:
            return False, [], set(), 0
        return True, [] if standard(state) else [(ft[0], state)], {ft[0]} if standard(state) else set(), 0
    at = states if states is not None else {}
    at[0] = state
    work = [0]
    ok, odd, std = True, {}, set()
    kept = VOLM                     # volatile registers back at their entry value at every return

    def leave(tgt, regs, slots):
        nonlocal ok
        st = (tuple(regs), frozenset(slots.items()))
        if standard(st):
            if tgt:
                std.add(tgt)
        elif not tgt or regs[4] is None:
            ok = False
        else:
            # Only what the target can restore from matters.
            st = (tuple(v if v and v[0] in "ES" else None for v in regs),
                  frozenset((k, v) for k, v in slots.items() if v[0] in "ES"))
            odd.setdefault(tgt, set()).add(st)

    def flow(a, regs, slots):
        j = by.get(a) if a >= 0 else -a - 1
        if j is None:
            return
        old = at.get(j)
        if old is None:
            at[j] = (tuple(regs), frozenset(slots.items()))
            work.append(j)
            return
        r = tuple(x if x == y else None for x, y in zip(old[0], regs))
        s = old[1] & slots.items() if old[1] else old[1]
        if r != old[0] or s != old[1]:
            at[j] = (r, frozenset(s))
            work.append(j)
    joins = {by[a] for i in insns for a in i.goto if a in by}
    count = 0
    while work and ok:
        k = work.pop()
        regs, slots = list(at[k][0]), dict(at[k][1])
        while True:
            count += 1
            if count > 400000:
                return False, [], set(), 0
            ins = insns[k]
            if ins.ret:
                b = " " in ins.asm and re.search(r"ret\w* (0x)?0*[1-9a-f]", ins.asm)
                if b or not standard((regs, None)):
                    ok = False
                kept &= sum(VBIT[r] for r in VOL if regs[IDX[r]] == ("E", IDX[r]))
                break
            if ins.ljump:                       # unrecovered jump: a tail call, or unknown
                if not standard((regs, None)):
                    ok = False
                break
            for tgt, _how, const in ins.tails:
                leave(tgt, regs, slots)
            step(regs, slots, ins, w)
            for a in ins.goto:
                flow(a, regs, slots)
            if not ins.fall:
                break
            if k + 1 >= n:
                if ft:
                    leave(ft[0], regs, slots)
                break
            k += 1
            if k in joins or k in at:
                flow(-k - 1, regs, slots)
                break
    return ok, [(t, s) for t, ss in odd.items() for s in ss], std, kept


def nonvolatile_flow(insns, by, ft, at, w):
    """(nonvolatile registers whose entry value is used for something else than
    saving it, {callee: those that still hold it at a call or jump}, those
    written).  at: the entry states stack_check found, which tell a store to
    the stack from others."""
    n = len(insns)
    if not n:
        return 0, {ft[0] or "?": NVM} if ft else {}, 0
    saves = set()
    for k in at:
        regs, slots = list(at[k][0]), dict(at[k][1])
        while k < n:
            ins = insns[k]
            mn, ops = decode(ins.asm)
            if mn == "push" and ops[0][0] == "r":
                saves.add(k)
            elif mn == "mov" and len(ops) == 2 and ops[0][0] == "m" and ops[1][0] == "r" and ops[0][1] == 8 \
                    and ops[0][2] is not None and ops[0][2] >= 0 and not ops[0][3]:
                b = regs[ops[0][2]]
                if b and b[0] == "S":
                    saves.add(k)
            if ins.ret or ins.ljump or not ins.fall:
                break
            step(regs, slots, ins, w)
            k += 1
            if k in at:
                break
    ent, seen, work = [0] * n, {0}, [0]
    ent[0] = NVM
    used, passes, written = 0, {}, 0
    while work:
        k = work.pop()
        ins = insns[k]
        e = ent[k]
        if k not in saves and not SAVE.match(ins.asm.strip()):
            used |= whole(ins.use) & e
        out = [t[0] or ("?" if t[2] else t[1]) for t in ins.tails] + ([ins.site] if ins.site else [])
        if ins.ljump:
            out.append("?")
        for g in out:
            passes[g] = passes.get(g, 0) | e
        written |= ins.write & NVM
        e &= ~whole(ins.kill)
        nxt = [by[a] for a in ins.goto if a in by]
        if ins.ljump:
            nxt = range(n)
        if ins.fall and k + 1 < n:
            nxt = [*nxt, k + 1]
        elif ins.fall and ft:
            passes[ft[0] or "?"] = passes.get(ft[0] or "?", 0) | e
        for j in nxt:
            if j not in seen or e & ~ent[j]:
                seen.add(j)
                ent[j] |= e
                work.append(j)
    return used, passes, written


# ------------------------------------------------------------------- stages


def _init(path):
    _G.update(pickle.loads(Path(path).read_bytes()) if path else {})


def _text(p):
    """A unit with its literal targets turned into X2_DIRECT."""
    entries = _G["entries"]
    return DIRECT_CONST.sub(lambda m: f"X2_DIRECT(L_{int(m.group(1), 16):012X}, 0x{m.group(1)}ull)"
                            if int(m.group(1), 16) in entries else m.group(0), Path(p).read_text(encoding="utf-8"))


def _stage_writes(p):
    L = _lift()
    out = {}
    for m in FN.finditer(_text(p)):
        body = m.group(2)
        landing = "X2_EH_ENTER" in body or not _TAG.search(body)
        extra = 0
        if landing:                 # its entry writes the arguments to the record
            extra = sum(L.FIELD_BIT[r] for r in ("rax", "rsp", *ARGS))
        else:
            body = reachable_text(body)
        own = L.written_bits(body) | extra
        out[m.group(1)] = (own, set(L._DIRECT_CALLEE_RE.findall(body)), bool(L._INDIRECT_RE.search(body)), landing)
    return out


def _stage_flow(p):
    w = _G["w"]
    out = {}
    for m in FN.finditer(_text(p)):
        name, body = m.group(1), m.group(2)
        insns, by, ft, lj = parse(body)
        v = volatile_flow(insns, by, ft, w)
        at = {}
        check = stack_check(insns, by, ft, STD, w, at)
        nv = nonvolatile_flow(insns, by, ft, at, w)
        # Registers only saved and given back (the stack probe's r10 and r11)
        # are not input.
        kept = check[3] if check[0] and not check[1] and not check[2] else 0
        out[name] = (v[:6] + (v[6] | v[7] & ~both(kept), v[8]), check[:3], nv)
    return out


def _stage_contexts(job):
    p, wanted = job
    w = _G["w"]
    out = {}
    text = _text(p)
    for m in FN.finditer(text):
        if m.group(1) in wanted:
            insns, by, ft, lj = parse(m.group(2))
            for st in wanted[m.group(1)]:
                out[m.group(1), st] = stack_check(insns, by, ft, st, w)[:3]
    return out


def analyse(files, entries, pointers, imports=frozenset(), frame_reg=None, jobs=None):
    """The facts of the module docstring for a whole program.  pointers: the
    code addresses that occur as data in the image; imports: the addresses of
    its import slots; frame_reg(va): the frame pointer that the unwind data
    names for the code there, or None."""
    L = _lift()
    jobs = jobs or min(os.cpu_count() or 4, 16)
    files = [str(f) for f in files]
    tmp = Path(tempfile.mkdtemp(prefix="x2regcall"))
    share = tmp / "facts.pickle"
    stats = {}
    try:
        share.write_bytes(pickle.dumps({"entries": entries, "imports": imports}))
        summary, unit = {}, {}
        with ProcessPoolExecutor(jobs, initializer=_init, initargs=(str(share),)) as ex:
            for p, r in zip(files, ex.map(_stage_writes, files)):
                summary.update(r)
                unit.update(dict.fromkeys(r, p))
        full = L.callee_writes({f: s[:3] for f, s in summary.items()})
        gp = {r: L.FIELD_BIT[r] for r in GPR}
        wv = {f: sum(VBIT[r] for r in GPR if m & gp[r]) for f, m in full.items()}
        share.write_bytes(pickle.dumps({"entries": entries, "imports": imports, "w": wv}))
        flow, nonvol = {}, {}
        ctx = {}                    # (function, state) -> result
        with ProcessPoolExecutor(jobs, initializer=_init, initargs=(str(share),)) as ex:
            for r in ex.map(_stage_flow, files):
                flow.update({f: x[:2] for f, x in r.items()})
                nonvol.update({f: x[2] for f, x in r.items()})
            todo = {(t, s) for v, (ok, odd, std) in flow.values() if ok for t, s in odd}
            rounds = 0
            many = {}
            while todo and rounds < 40:
                rounds += 1
                by_file = {}
                for t, s in todo:
                    many[t] = many.get(t, 0) + 1
                    if t in unit and many[t] <= 200:
                        by_file.setdefault(unit[t], {}).setdefault(t, []).append(s)
                    else:
                        ctx[t, s] = (False, [], set())
                for r in ex.map(_stage_contexts, by_file.items()):
                    ctx.update(r)
                todo = {(t, s) for k in todo if k in ctx for t, s in ctx[k][1] if ctx[k][0]} - ctx.keys()
            stats["chunk states followed"] = len(ctx)
        landing = {f for f, s in summary.items() if s[3]}
        # V: greatest solution -- start from everything that checks out by
        # itself and take away what depends on something that does not.
        nodes = {(f, None): r[1] for f, r in flow.items()}
        nodes.update(ctx)
        users, bad = {}, []
        for k, (ok, odd, std) in nodes.items():
            deps = list(odd) + [(t, None) for t in std]
            if not ok or any(d not in nodes for d in deps):
                bad.append(k)
            for d in deps:
                users.setdefault(d, []).append(k)
        failed = set(bad)
        while bad:
            for k in users.get(bad.pop(), ()):
                if k not in failed:
                    failed.add(k)
                    bad.append(k)
        V = {f for f in flow if (f, None) not in failed}
        # Functions called (not jumped to) without that proof give rsp back in
        # the record, and so do the functions they jump to.
        jumps = {}
        for k, (ok, odd, std) in nodes.items():
            jumps.setdefault(k[0], set()).update([t for t, _ in odd], std)
        # (a failed check stops early, so take every direct jump target there)
        SR = set(flow) - V
        work = list(SR)
        while work:
            f = work.pop()
            for t in summary[f][1] if f not in V else jumps.get(f, ()):
                if t in flow and t not in SR:
                    SR.add(t)
                    work.append(t)
        CLEAN = V - SR - landing - {t for _, odd, _ in nodes.values() for t, _ in odd}
        RN, users = {}, {}
        for f, (used, passes, _) in nonvol.items():
            RN[f] = used
            for g, m in passes.items():
                if g in flow:
                    users.setdefault(g, []).append((f, m))
        work = [f for f, m in RN.items() if m]
        while work:
            g = work.pop()
            for f, m in users.get(g, ()):
                m &= RN[g] & ~RN[f]
                if m:
                    RN[f] |= m
                    work.append(f)
        NVW = {f: x[2] for f, x in nonvol.items()}
        FR = {}
        for f in CLEAN:
            r = frame_reg(int(f[2:], 16)) if frame_reg else None
            if r is not None and 1 << r & NVW[f]:
                FR[f] = 1 << r
        # N: volatile registers read after a direct call has written them.
        N, seeds, after_ind = {}, 0, {}
        late = {}
        for f, (v, _) in flow.items():
            for g, m in v[2].items():
                if m & ~RAX:
                    N[g] = N.get(g, 0) | m & ~RAX
                    seeds += 1
            if v[3]:
                after_ind[f] = v[3]
            for who, bit, nxt in v[4]:
                late.setdefault(nxt, []).append((who, bit))
        # A leftover can also be read by the next function called: assembly code
        # passes values that way.  Reads count that follow from an actual use
        # (RD); what an indirect call merely passes on does not.
        RD = {f: v[6] for f, (v, _) in flow.items()}
        users = {}
        for f, (v, _) in flow.items():
            for g, e in v[1].items():
                if g in flow:
                    users.setdefault(g, []).append((f, e))
        work = list(RD)
        while work:
            g = work.pop()
            for f, e in users.get(g, ()):
                m = RD[g] & e & ~RD[f]
                if m:
                    RD[f] |= m
                    work.append(f)
        handed = 0
        for nxt, rows in late.items():
            m = RD.get(nxt, 0)
            for who, bit in rows:
                if m & bit & ~both(RAX):
                    N[who] = N.get(who, 0) | whole(m & bit)
                    handed += 1
        work = list(N)
        while work:
            f = work.pop()
            for g, m in flow[f][0][5].items() if f in flow else ():
                m &= N[f] & wv.get(g, 0) & ~N.get(g, 0) & ~RAX
                if g not in flow:
                    continue
                if m:
                    N[g] = N.get(g, 0) | m
                    work.append(g)
        # KEEP: functions that may return with rax as they found it.  Compilers
        # know that of __security_check_cookie and leave a return value in rax
        # across it.  (A new low byte is a result.)  WANT: functions after which
        # somebody reads rax, or returns it to a caller that may.
        KEEP = {f for f, (v, _) in flow.items() if v[7] & RAX}
        users = {}
        for f, (v, _) in flow.items():
            for g, e in v[1].items():
                if e & RAX and g in flow and v[5].get(g, 0) & RAX:
                    users.setdefault(g, []).append(f)
        work = list(KEEP)
        while work:
            for f in users.get(work.pop(), ()):
                if f not in KEEP:
                    KEEP.add(f)
                    work.append(f)
        called = {g for s in summary.values() for g in s[1]}
        WANT = {f for f in flow if f not in called or int(f[2:], 16) in pointers}
        for f, (v, _) in flow.items():
            WANT.update(g for g, m in v[2].items() if m & RAX)
        for nxt, rows in late.items():
            if RD.get(nxt, 0) & both(RAX):
                WANT.update(who for who, bit in rows if bit & both(RAX))
        work = list(WANT)
        while work:
            f = work.pop()
            for g, m in flow[f][0][5].items() if f in flow else ():
                if m & RAX and g not in WANT:
                    WANT.add(g)
                    work.append(g)
        # LI: least solution over the call graph.  An indirect call passes the
        # argument registers; one through a register or a variable also rax,
        # r10 and r11 (IR) if some function whose address is taken reads them:
        # Control Flow Guard's dispatch thunk takes its target in rax.
        LI, users, ind = {}, {}, {}
        for f, (v, _) in flow.items():
            # A landing frame can be resumed anywhere: every register may be read.
            m = VOLM if f in landing else v[0]
            for g, e in v[1].items():
                e = whole(e)
                if g in (INDIRECT, INDIRECT_REG):
                    m |= e & ARGM
                    if g == INDIRECT_REG:
                        ind[f] = e
                elif g == "?" or g not in flow:
                    m |= e
                else:
                    users.setdefault(g, []).append((f, e))
            LI[f] = (m | N.get(f, 0) | (RAX if f in KEEP and f in WANT else 0)) & VOLM
        IR, work = 0, list(LI)
        while True:
            while work:
                g = work.pop()
                for f, e in users.get(g, ()):
                    m = LI[g] & e & ~LI[f]
                    if m:
                        LI[f] |= m
                        work.append(f)
            more = 0
            for f, m in LI.items():
                if m & (RAX | R1011) & ~IR and f not in landing and (f not in called or int(f[2:], 16) in pointers):
                    more |= m & (RAX | R1011)
            if not more & ~IR:
                break
            IR |= more
            for f, e in ind.items():
                if e & IR & ~LI[f]:
                    LI[f] |= e & IR
                    work.append(f)
        stats.update({
            "functions": len(flow), "restore rsp and nonvolatile registers (proved)": len(V),
            "return rsp in the record": len(SR),
            "keep nonvolatile registers out of the record": len(CLEAN),
            "need a nonvolatile register of the caller": sum(1 for f in RN if RN[f]),
            "with a frame pointer": len(FR),
            "functions whose leftover registers a caller reads": len(N), "of them read directly": seeds,
            "functions reading a volatile register an indirect call left": len(after_ind),
            "leftovers read by the next function called": handed,
            "functions that may return the rax they were given": len(KEEP & WANT),
            "functions reading rax, r10 or r11 at entry": sum(1 for f in LI if LI[f] & (RAX | R1011)),
            "registers passed by calls through a register or variable besides the arguments": " ".join(r for r in ("rax", "r10", "r11") if IR & VBIT[r]) or "none"})
        return {"entries": entries, "imports": imports, "full": full, "w": wv, "V": V, "SR": SR, "N": N, "LI": LI, "IR": IR, "landing": landing,
                "CLEAN": CLEAN, "RN": RN, "NVW": NVW, "FR": FR}, stats, \
            {"ind": after_ind, "late": late, "RD": RD, "seeds": {f: v[2] for f, (v, _) in flow.items() if v[2]},
             "failed": {f for f, _ in failed if _ is None}, "called": called, "nodes": nodes, "flow": flow, "nonvol": nonvol}
    finally:
        share.unlink(missing_ok=True)
        tmp.rmdir()


# ------------------------------------------------------------------ emission
_SYNC = re.compile(r"X2_SYNC\(0x([0-9A-F]+)\) (X2_DIRECT|dispatch|dispatch_jmp|x2_bad_tail_jump)\(")
_RET = re.compile(r"X2_RET\(0x([0-9A-F]+)\) return;")
_TAG = re.compile(r"X2_(?:SYNC|RET)\(0x[0-9A-F]+\)")
SIGNATURE = "(CPU *X2_RESTRICT %s, uint64_t a_sp, uint64_t a_cx, uint64_t a_dx, uint64_t a_r8, uint64_t a_r9)"


def _record_function(name, body, f):
    """A function with a landing frame works on the caller's record itself."""
    def direct(m):
        g = m.group(1)
        return "X2_RCALL(c, %s, %d, %d)" % (g, g in f["V"], bool(f["w"].get(g, RAX) & RAX))
    body = re.sub(r"\bX2_DIRECT\((L_\w+), 0x[0-9A-Fa-f]+ull\)", direct, body)
    body = re.sub(r"\breturn;", "return c->rax;", body)
    return ("uint64_t %s" + SIGNATURE % "c" + "\n{\n    X2_RECORD_ARGS(c);\n%s    return c->rax;\n}\n") % (name, body)


def _local_function(name, body, f, stats):
    L = _lift()
    bit = L.FIELD_BIT
    gp_fields = {r: bit[r] for r in GPR}

    def fmask(m):                   # a register mask as a field mask
        return sum(gp_fields[r] for r in GPR if m & VBIT[r])
    ALWAYS = L.ALL_FIELDS & ~fmask(VOLM | RSP)      # stored wherever sync_marks says
    # SSE registers: see lift64.localize.
    sites = len(_SYNC.findall(body))
    touched = L.touched_bits(body)
    tx = touched & L.XMM_BITS
    if not sites:
        xmm = tx if L.LEAF_XMM else 0
        kind = "leaf functions with local SSE registers"
    else:
        refs = len(re.findall(r"(?<!\w)c->xmm\[", body))
        nregs = bin(tx).count("1")
        xmm = tx if L.XMM_ALL and nregs and refs >= L.XMM_DENSITY * sites * nregs else 0
        kind = "calling functions with local SSE registers"
    if xmm:
        stats[kind] = stats.get(kind, 0) + 1
    else:
        body = re.sub(r"(?<!\w)c->xmm\[", "gc->xmm[", body)
        body = re.sub(r"(?<!\w)c->xmm_hi\[", "gc->xmm_hi[", body)
    fields = L.FIELDS if xmm else L.LOCAL_FIELDS
    touched = L.touched_bits(body)
    li, need_back, sr = f["LI"].get(name, VOLM), f["N"].get(name, 0), name in f["SR"]
    passed = 0
    for m in _SYNC.finditer(body):
        g = body[m.end():].split(",")[0].strip() if m.group(2) == "X2_DIRECT" else None
        passed |= f["LI"].get(g, VOLM) & ARGM if g else ARGM
    regs = sum(VBIT[r] for r in GPR if touched & gp_fields[r])
    live = regs & VOLM | passed | need_back

    def back(m):                    # leftovers a caller of this function reads
        return ["gc->%s = _l.%s" % (r, r) for r in VOL[1:] if m & VBIT[r]]
    clean = name in f["CLEAN"]
    nvw, frame = f["NVW"].get(name, 0) & regs, f["FR"].get(name, 0)
    dirty = 0                       # nonvolatile registers of this function that get into the record

    def nonvolatile(mask, m):       # what sync_marks asks to store, with those registers decided here
        return mask & ~fmask(NVM) | fmask(nvw & m) if clean else mask
    if clean:                       # known before the first return is written
        for s in _SYNC.finditer(body):
            if s.group(2) == "x2_bad_tail_jump" or TAIL.match(body[L._close(body, s.end()):]):
                continue
            g = body[s.end():].split(",")[0].strip() if s.group(2) == "X2_DIRECT" else None
            dirty |= nvw & (frame if not g else frame | f["RN"].get(g, NVM) if g in f["V"] else NVM)
    out, pos = [], 0
    for s in _SYNC.finditer(body):
        if s.start() < pos:
            raise ValueError(f"{name}: nested exit")
        end = L._close(body, s.end())
        args = body[s.end():end - 1]
        mask = int(s.group(1), 16)
        out.append(body[pos:s.start()])
        pos = end
        if s.group(2) == "x2_bad_tail_jump":
            out.append("(gc->rsp = _l.rsp, x2_bad_tail_jump(gc, %s))" % args[3:])
            continue
        r = TAIL.match(body[end:])
        g = args.split(",")[0].strip() if s.group(2) == "X2_DIRECT" else None
        if r:                       # the target may be a piece of this function
            need = NVM if g and g not in f["CLEAN"] else dirty
        else:
            need = frame if not g else frame | f["RN"].get(g, NVM) if g in f["V"] else NVM
        stores = nonvolatile(mask, need) & ALWAYS | xmm
        if g:
            want = f["LI"].get(g, VOLM)
            stores |= mask & fmask(want & (RAX | R1011))
            call = "%s(gc, _l.rsp, %s)" % (g, ", ".join("_l.%s" % v if want & VBIT[v] else "X2_ANY" for v in ARGS))
            w, wf = f["w"].get(g, GPM), f["full"].get(g, L.ALL_FIELDS)
            proved, extra = g in f["V"], f["N"].get(g, 0)
        else:
            asm = re.compile(r"/\* [0-9A-F]{12}: (.*?) \*/").search(body, end)
            plain = not r and asm and ordinary_call(asm.group(1), body[body.rfind("\n", 0, s.start()):end])
            stores |= mask & fmask(0 if plain else RAX | R1011 if r else f["IR"])
            call = ("x2_jump" if r and sr else "x2_call") + "(gc, _l.rsp, _l.rcx, _l.rdx, _l.r8, _l.r9, %s)" % args[3:]
            w, wf, proved, extra = GPM, L.ALL_FIELDS, True, 0
        st = [x for x in (L._stores(stores, fields),) if x != "(void)0"]
        if r:
            pos = end + r.end()
            st += back(need_back & ~w if g else 0)
            if sr and not g:
                stats["indirect jumps out of functions without proof"] = stats.get("indirect jumps out of functions without proof", 0) + 1
            out.append("".join("%s; " % x for x in st) + "return %s;" % call)
            continue
        seq = st + ["_l.rax = " + call if w & RAX else "(void)" + call,
                    "_l.rsp += 8" if proved else "_l.rsp = gc->rsp"]
        for v in VOL[1:]:
            if w & live & VBIT[v]:
                seq.append("_l.%s = %s" % (v, "gc->" + v if extra & VBIT[v] else "X2_ANY"))
        reload = touched & wf & ~fmask(GPM)
        if not proved:
            reload |= touched & wf & fmask(NVM)
        seq += [f"_l.{x} = gc->{x}" for x in fields if reload & bit[x]]
        out.append("(%s)" % ", ".join(seq))
        stats["call sites"] = stats.get("call sites", 0) + 1
        stats["of them reloading from the record"] = stats.get("of them reloading from the record", 0) + ("= gc->" in seq[-1] or not proved)
    out.append(body[pos:])

    def ret(m):
        st = L._stores(nonvolatile(int(m.group(1), 16), dirty) & ALWAYS | xmm | (bit["rsp"] if sr else 0), fields)
        return "{ %s; return _l.rax; }" % ", ".join([st] + back(need_back))
    body = _RET.sub(ret, "".join(out))
    if _TAG.search(body):
        raise ValueError(f"{name}: unresolved tag {_TAG.search(body).group(0)}")
    bad = re.search(r"\b(?:dispatch|dispatch_jmp|x2_bad_tail_jump)\(c\b|\bX2_DIRECT\(|\breturn;", body)
    if bad:
        raise ValueError(f"{name}: exit left over: {body[bad.start():bad.start() + 60]}")
    init = ["_l.rsp = a_sp"]
    for v in VOL:
        b = VBIT[v]
        if v in PARAM:
            if live & b:
                init.append("_l.%s = %s" % (v, PARAM[v]))
        elif live & b or v == "rax":
            init.append("_l.%s = %s" % (v, "gc->" + v if li & b else "X2_ANY"))
    init += [f"_l.{x} = gc->{x}" for x in fields if touched & bit[x] & ~fmask(VOLM | RSP)]
    return ("uint64_t %s" + SIGNATURE % "gc" + "\n{\n    CPU _l, *const c = &_l;\n    %s;\n%s    return _l.rax;\n}\n") \
        % (name, ", ".join(init), body)


def _stage_emit(p):
    """Rewrite one unit in place; returns counters."""
    L = _lift()
    f = _G
    stats = {}
    text = _text(p)

    def stack(m):
        stats["stack accesses"] = stats.get("stack accesses", 0) + 1
        return "s" + m.group(0)
    text = re.sub(r"\b(?:rd|wr)(?:8|16|32|64|ss|sd|xm)\(\(?c->rsp\b", stack, text)
    text = re.sub(r"\b(?:push64|pop64)\(c\b", stack, text)

    def one(m):
        name, body = m.group(1), m.group(2)
        if name in f["landing"] or not _TAG.search(body):
            stats["functions on the caller's record"] = stats.get("functions on the caller's record", 0) + 1
            return _record_function(name, _TAG.sub("", body), f)
        stats["functions on a local record"] = stats.get("functions on a local record", 0) + 1
        return _local_function(name, body, f, stats)
    text = FN.sub(one, text)
    if _TAG.search(text):
        raise ValueError(f"{p}: tag outside a recognised function")
    text, n = L.nonnull_operands(text)
    stats["operands without the address-0 test"] = n
    if not L.RIP_STORES:
        text = L.strip_rip(text)
    head = '#include "x2_lifted.h"\n'
    if "X2_EH_ENTER" in text or "x2_fpu_" in text:
        head += '#include "x2_eh.h"\n'
    Path(p).write_text(L.mark_unoptimized(head + text), encoding="utf-8")
    return stats


def emit(files, facts, jobs=None):
    jobs = jobs or min(os.cpu_count() or 4, 16)
    fd, share = tempfile.mkstemp(suffix=".pickle", prefix="x2regcall")
    os.close(fd)
    total = {}
    try:
        Path(share).write_bytes(pickle.dumps(facts))
        with ProcessPoolExecutor(jobs, initializer=_init, initargs=(share,)) as ex:
            for r in ex.map(_stage_emit, [str(x) for x in files]):
                for k, v in r.items():
                    total[k] = total.get(k, 0) + v
    finally:
        os.unlink(share)
    return total


def headers(gen):
    """Prototypes and the dispatch table with the new signature."""
    p = Path(gen) / "recomp_funcs.h"
    p.write_text(re.sub(r"^void (L_\w+)\(CPU \*c\);", r"X2_GUEST_FN(\1);", p.read_text(), flags=re.M)
                 .replace('#include "cpu64.h"\n', '#include "cpu64.h"\n#include "x2_call.h"\n', 1))
    p = Path(gen) / "recomp_dispatch.h"
    p.write_text(p.read_text().replace("void (*fn)(CPU *);", "x2_guest_fn *fn;")
                 .replace('#include "cpu64.h"\n', '#include "cpu64.h"\n#include "x2_call.h"\n', 1))
