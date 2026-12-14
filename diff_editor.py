#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
diff_editor.py — editor de arquivos .diff/.patch, bloco a bloco (hunk a hunk)
=====================================================================================

* Não carrega o .diff inteiro na memória: na abertura, o arquivo é lido UMA vez em
  streaming só para anotar os offsets (posições em bytes) de cada cabeçalho
  "@@ -a,b +c,d @@". O conteúdo de cada bloco só é lido do disco quando você o abre.
  Apenas os blocos que você editou ficam na memória.
* Cores: linhas "-" em vermelho, "+" em verde, contexto neutro, "\\ No newline…" em
  cinza e linhas inválidas em amarelo. A calha à esquerda mostra os números de linha
  antigo/novo de cada linha.
* O cabeçalho "@@ … @@" é recalculado enquanto você digita. As contagens são feitas
  pelo `recountdiff` do patchutils de Tim Waugh (https://github.com/twaugh/patchutils),
  chamado bloco a bloco via stdin; os deslocamentos (+linha_nova) dos blocos seguintes
  seguem exatamente a mesma regra da segunda passada do recountdiff.
  Se o recountdiff não estiver instalado, uma contagem interna idêntica é usada.
* Ao salvar, o arquivo é regravado em streaming: só os blocos alterados (e os
  cabeçalhos dos blocos seguintes do mesmo arquivo) mudam; o resto é copiado byte a byte.
* "Ferramentas → Verificar com recountdiff" roda o recountdiff no arquivo salvo e
  informa se algum cabeçalho ainda diverge.

Requisitos
----------
* Python 3.8+ com Tkinter (Debian/Ubuntu: `sudo apt install python3-tk`).
* patchutils (twaugh). O projeto do GitHub não é uma biblioteca Python: são programas
  de linha de comando (C e Perl), e este editor os executa via subprocess.
    - Debian/Ubuntu: sudo apt install patchutils
    - Fedora:        sudo dnf install patchutils
    - macOS:         brew install patchutils
    - Windows:       MSYS2 (pacman -S patchutils) ou Cygwin; o recountdiff é um
                     script Perl, então é preciso ter `perl` no PATH.
    - Do código-fonte: git clone https://github.com/twaugh/patchutils
                       ./bootstrap && ./configure && make && sudo make install
  Para indicar outro executável: --recountdiff CAMINHO ou a variável RECOUNTDIFF.

Uso
---
    python3 diff_editor.py [arquivo.diff] [--recountdiff /caminho/recountdiff]

Atalhos
-------
    Ctrl+O abrir · Ctrl+S salvar · Ctrl+Shift+S salvar como
    Alt+↓ / Alt+↑ (ou Ctrl+PgDn / Ctrl+PgUp) próximo / bloco anterior
    Ctrl+G ir para o bloco nº · Ctrl+Z / Ctrl+Y desfazer / refazer
    Ctrl+1 transforma a(s) linha(s) em contexto " "
    Ctrl+2 transforma em remoção "-"      Ctrl+3 transforma em adição "+"
    F1 ajuda
"""

import argparse
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from array import array
from collections import deque

try:
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ImportError:  # pragma: no cover
    tk = None

# --------------------------------------------------------------------------- #
#  Regras de diff unificado (espelham o recountdiff do patchutils)
# --------------------------------------------------------------------------- #

# Mesmo padrão do recountdiff: /^@@ -(\d+),?(\d+)? \+(\d+),?(\d+)? @@(.*)$/
HUNK_RE = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@([^\r\n]*)")
PERL_SPACE = " \t\r\f\v"  # o que o \s do Perl aceita no início da linha


def parse_header(line):
    """b'@@ -a,b +c,d @@ func' -> (a, b, c, d, b' func') ou None."""
    m = HUNK_RE.match(line)
    if not m:
        return None
    a, b, c, d, misc = m.groups()
    return (int(a), 1 if b is None else int(b),
            int(c), 1 if d is None else int(d), misc)


def format_header(o, oc, n, nc, misc=b""):
    """Formata como o recountdiff: omite ',1'."""
    s = "@@ -%d" % o
    if oc != 1:
        s += ",%d" % oc
    s += " +%d" % n
    if nc != 1:
        s += ",%d" % nc
    return s.encode("ascii") + b" @@" + misc


def recount_starts(hdr_old_start, hdr_old_count, old_cnt, new_cnt, offset):
    """Regra das duas passadas do recountdiff para a linha inicial antiga e nova.
    offset = soma de (novas - antigas) dos blocos anteriores do mesmo arquivo."""
    o = hdr_old_start + (1 if hdr_old_count == 0 else 0)
    if old_cnt == 0:
        o -= 1
    n = o + offset + (1 if old_cnt == 0 else 0) - (1 if new_cnt == 0 else 0)
    return o, n


def classify(line):
    """'ctx', 'del', 'add', 'meta' (\\ No newline…) ou 'bad' — como o recountdiff."""
    if line == "" or line[0] in PERL_SPACE:
        return "ctx"
    c = line[0]
    if c == "+":
        return "add"
    if c == "-":
        return "del"
    if c == "\\":
        return "meta"
    return "bad"


def py_count(lines):
    """Contagem interna (idêntica à 1ª passada do recountdiff). -> (antigas, novas, ruins)"""
    oc = nc = 0
    bad = []
    for i, l in enumerate(lines):
        k = classify(l)
        if k == "ctx":
            oc += 1
            nc += 1
        elif k == "add":
            nc += 1
        elif k == "del":
            oc += 1
        elif k == "bad":
            bad.append(i)
    return oc, nc, bad


# --------------------------------------------------------------------------- #
#  patchutils (twaugh): recountdiff
# --------------------------------------------------------------------------- #

class Recountdiff:
    """Chama o `recountdiff` do patchutils. Cada bloco é enviado sozinho via stdin
    (com um cabeçalho de arquivo mínimo), então nunca é preciso passar o .diff inteiro."""

    def __init__(self, path=None):
        self.cmd = None
        self.version = ""
        cand = path or os.environ.get("RECOUNTDIFF") or shutil.which("recountdiff")
        if not cand:
            return
        cmd = [cand]
        if os.name == "nt" and not cand.lower().endswith((".exe", ".bat", ".cmd")):
            perl = shutil.which("perl")  # no Windows o script Perl precisa do perl
            if not perl:
                return
            cmd = [perl, cand]
        try:
            r = self._run(cmd + ["--version"], b"", timeout=10)
            out = r.stdout.decode("utf-8", "replace").strip()
            if r.returncode == 0 and "patchutils" in out:
                self.cmd = cmd
                self.version = out.splitlines()[0]
        except (OSError, subprocess.SubprocessError):
            pass

    @property
    def available(self):
        return self.cmd is not None

    @staticmethod
    def _run(cmd, data, timeout=30):
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        return subprocess.run(cmd, input=data, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout, **kw)

    def count(self, lines):
        """Recontagem de um bloco pelo recountdiff -> (antigas, novas)."""
        if not lines:
            return 0, 0
        body = "\n".join(lines).encode("utf-8", "surrogateescape")
        data = b"--- a\n+++ b\n@@ -1 +1 @@\n" + body + b"\n"
        r = self._run(self.cmd, data)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "replace"))
        for ln in r.stdout.split(b"\n"):
            h = parse_header(ln)
            if h:
                return h[1], h[3]
        raise RuntimeError("saída inesperada do recountdiff")

    def verify_file(self, path, progress=None):
        """Roda o recountdiff no arquivo inteiro e compara linha a linha em streaming.
        -> (cabeçalhos divergentes, nº da 1ª linha divergente ou None, outras linhas divergentes)"""
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000
        p = subprocess.Popen(self.cmd + [path], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, **kw)
        hdr_diff = other = 0
        first = None
        with open(path, "rb") as f:
            for n, (a, b) in enumerate(zip(f, p.stdout), 1):
                if a.rstrip(b"\r\n") != b.rstrip(b"\r\n"):
                    if a.startswith(b"@@"):
                        hdr_diff += 1
                    else:
                        other += 1
                    if first is None:
                        first = n
                if progress and n % 50000 == 0:
                    progress(n)
        p.stdout.close()
        p.wait()
        return hdr_diff, first, other


# --------------------------------------------------------------------------- #
#  Índice do arquivo: só offsets, nunca o conteúdo
# --------------------------------------------------------------------------- #

class _Peek:
    def __init__(self, it):
        self.it = it
        self.buf = deque()

    def peek(self, k=0):
        while len(self.buf) <= k:
            try:
                self.buf.append(next(self.it))
            except StopIteration:
                return None
        return self.buf[k]

    def next(self):
        if self.buf:
            return self.buf.popleft()
        return next(self.it, None)


def _lines_with_offsets(f):
    off = f.tell()
    for line in f:
        yield off, line
        off += len(line)


def _file_name(minus, plus):
    def clean(l, tag):
        s = l[len(tag):].rstrip(b"\r\n").split(b"\t")[0].strip()
        s = s.decode("utf-8", "replace")
        if s.startswith(('"a/', '"b/')):
            s = '"' + s[3:]
        elif s.startswith(("a/", "b/")):
            s = s[2:]
        return s
    p = clean(plus, b"+++ ")
    if p == "/dev/null" and minus:
        return clean(minus, b"--- ")
    return p


class DiffIndex:
    """Mapa de offsets de cada arquivo/bloco do diff (arrays compactos de inteiros)."""

    def __init__(self, path):
        self.path = path
        self.h_hdr = array("q")   # offset da linha "@@"
        self.h_body = array("q")  # offset da 1ª linha do corpo
        self.h_end = array("q")   # offset logo após a última linha do corpo
        self.h_file = array("q")  # índice do arquivo dono do bloco
        self.files = []           # [nome, offset_inicio, 1º_bloco, nº_blocos]
        self.size = 0
        self.mtime = 0.0

    def __len__(self):
        return len(self.h_hdr)

    def build(self, progress=None):
        st = os.stat(self.path)
        self.size, self.mtime = st.st_size, st.st_mtime
        with open(self.path, "rb") as f:
            p = _Peek(_lines_with_offsets(f))
            state = 0          # 0 procura '--- ', 1 espera '+++ ', 2 espera '@@'
            cand = None        # offset de 'diff ...'/'Index:' antes do '--- '
            minus_off = minus_line = None
            cur_file = -1
            nlines = 0
            while True:
                item = p.next()
                if item is None:
                    break
                off, line = item
                nlines += 1
                if progress and nlines % 100000 == 0:
                    progress(off, self.size)
                if state == 2:
                    h = parse_header(line)
                    if h:
                        self._read_hunk(p, off, line, h, cur_file)
                        self.files[cur_file][3] += 1
                        continue
                    state = 0  # cai para o estado 0 com a mesma linha
                if state == 1:
                    if line.startswith(b"+++ "):
                        start = cand if cand is not None else minus_off
                        self.files.append([_file_name(minus_line, line), start,
                                           len(self.h_hdr), 0])
                        cur_file = len(self.files) - 1
                        cand = None
                        state = 2
                        continue
                    if line.startswith(b"--- "):
                        minus_off, minus_line = off, line
                        continue
                    state = 0
                if state == 0:
                    if line.startswith(b"--- "):
                        minus_off, minus_line = off, line
                        state = 1
                    elif line.startswith((b"diff ", b"Index: ")):
                        cand = off
        if progress:
            progress(self.size, self.size)

    def _read_hunk(self, p, off, line, h, cur_file):
        rem_o, rem_n = h[1], h[3]
        body = off + len(line)
        end = body
        while True:
            nxt = p.peek(0)
            if nxt is None:
                break
            noff, nl = nxt
            satisfied = rem_o <= 0 and rem_n <= 0
            s = nl.rstrip(b"\r\n")
            c = nl[:1]
            ok = False
            if s == b"":
                if not satisfied:
                    ok = True
                else:  # linhas vazias no fim de um bloco já completo: só se vier mais corpo
                    n1 = p.peek(1)
                    ok = n1 is not None and n1[1][:1] in (b" ", b"+", b"-", b"\\") \
                        and not n1[1].startswith((b"--- ", b"-- \n", b"-- \r"))
            elif c in (b" ", b"\t", b"\r", b"\f", b"\v", b"+", b"\\"):
                ok = True
            elif c == b"-":
                ok = True
                if nl.startswith(b"--- "):
                    n2 = p.peek(2)  # mesma regra do recountdiff: '--- ' seguido de '@' 2 linhas abaixo
                    if n2 is not None and n2[1][:1] == b"@":
                        ok = False
                elif s == b"-- " and satisfied:  # assinatura do git format-patch
                    ok = False
            if not ok:
                break
            p.next()
            end = noff + len(nl)
            k = c if s != b"" else b" "
            if k in (b"+",):
                rem_n -= 1
            elif k == b"-":
                rem_o -= 1
            elif k != b"\\":
                rem_o -= 1
                rem_n -= 1
        self.h_hdr.append(off)
        self.h_body.append(body)
        self.h_end.append(end)
        self.h_file.append(cur_file)

    # -- leitura sob demanda ---------------------------------------------------
    def read_header(self, i, f=None):
        own = f is None
        if own:
            f = open(self.path, "rb")
        try:
            f.seek(self.h_hdr[i])
            return f.readline()
        finally:
            if own:
                f.close()

    def read_hunk(self, i):
        with open(self.path, "rb") as f:
            f.seek(self.h_hdr[i])
            header = f.readline()
            f.seek(self.h_body[i])
            body = f.read(self.h_end[i] - self.h_body[i])
        return header, body

    def changed_on_disk(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return True
        return st.st_size != self.size or st.st_mtime != self.mtime


# --------------------------------------------------------------------------- #
#  Estado de um bloco carregado
# --------------------------------------------------------------------------- #

class HunkState:
    def __init__(self, idx, header, body):
        self.idx = idx
        h = parse_header(header)
        self.hdr = h  # (old_start, old_count, new_start, new_count, misc_bytes)
        self.hdr_eol = b"\r\n" if header.endswith(b"\r\n") else b"\n"
        self.final_nl = body.endswith(b"\n")
        lines = body.split(b"\n")
        if self.final_nl:
            lines.pop()
        self.crlf = bool(lines) and all(l.endswith(b"\r") for l in lines)
        if self.crlf:
            lines = [l[:-1] for l in lines]
        raw = b"\n".join(lines)
        try:
            self.text, self.enc = raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            self.text, self.enc = raw.decode("latin-1"), "latin-1"
        self.orig_text = self.text
        self.removed = False
        self.hdr_bad = False
        self.counts = None  # (antigas, novas) mais recentes

    def lines(self):
        t = self.text.rstrip("\n")
        return t.split("\n") if t else []

    @property
    def modified(self):
        return self.text.rstrip("\n") != self.orig_text.rstrip("\n")

    @property
    def needs_save(self):
        return self.removed or self.hdr_bad or self.modified

    @property
    def effectively_removed(self):
        return self.removed or not self.lines()

    def serialize(self):
        eol = "\r\n" if self.crlf else "\n"
        lines = [l if l != "" else " " for l in self.lines()]  # linha vazia -> " "
        s = eol.join(lines) + (eol if self.final_nl else "")
        return s.encode(self.enc, "surrogateescape" if self.enc == "utf-8" else "strict")


# --------------------------------------------------------------------------- #
#  Gravação em streaming
# --------------------------------------------------------------------------- #

def _copy(src, dst, a, b, bufsize=1 << 20):
    src.seek(a)
    left = b - a
    while left > 0:
        chunk = src.read(min(bufsize, left))
        if not chunk:
            break
        dst.write(chunk)
        left -= len(chunk)


def write_patch(index, edits, counts, out_path, progress=None):
    """Grava o diff com as edições. edits: {idx: HunkState}; counts: {idx: (antigas, novas)}."""
    with open(index.path, "rb") as f, open(out_path, "wb") as out:
        pos = 0
        for fi, (_name, fstart, first, n) in enumerate(index.files):
            if n == 0:
                continue
            rng = range(first, first + n)
            if all(i in edits and edits[i].effectively_removed for i in rng):
                _copy(f, out, pos, fstart)          # arquivo inteiro removido
                pos = index.h_end[first + n - 1]
                continue
            if not any(i in edits for i in rng):
                continue                            # copiado mais tarde, byte a byte
            offset = 0
            for i in rng:
                _copy(f, out, pos, index.h_hdr[i])
                hline = index.read_header(i, f)
                o0, oc0, _n0, nc0, misc = parse_header(hline)
                eol = b"\r\n" if hline.endswith(b"\r\n") else b"\n"
                st = edits.get(i)
                pos = index.h_end[i]
                if st is not None and st.effectively_removed:
                    continue
                oc, nc = counts[i] if st is not None else (oc0, nc0)
                o, nn = recount_starts(o0, oc0, oc, nc, offset)
                out.write(format_header(o, oc, nn, nc, misc) + eol)
                if st is not None:
                    out.write(st.serialize())
                else:
                    _copy(f, out, index.h_body[i], index.h_end[i])
                offset += nc - oc
            if progress:
                progress(pos, index.size)
        _copy(f, out, pos, index.size)


# --------------------------------------------------------------------------- #
#  Interface gráfica
# --------------------------------------------------------------------------- #

C = dict(
    bg="#fbfbfa", panel="#f4f4f2", fg="#1f2328", muted="#8a8f98", border="#e6e6e1",
    sel="#dde7ff", accent="#3d6fe0",
    del_bg="#ffeceb", del_fg="#b42318", add_bg="#e8f8ed", add_fg="#1a7f37",
    hdr="#6d4bd1", meta="#9aa0a6", bad_bg="#fff1b8", bad_fg="#7a5a00",
    warn="#b7791f", blank_bg="#fffbe6",
)


class HunkEditor(tk.Tk if tk else object):
    def __init__(self, path=None, recountdiff_path=None):
        super().__init__()
        self.title("Editor de hunks")
        self.geometry("1180x740")
        self.minsize(760, 420)
        self.configure(bg=C["bg"])

        self.rc = Recountdiff(recountdiff_path)
        self.index = None
        self.edits = {}           # idx -> HunkState (só blocos alterados ficam aqui)
        self.cur = None           # HunkState carregado no editor
        self.hdr_cache = {}       # file_idx -> [(old_start, old_count, new_count)] (só metadados)
        self.populated = set()    # arquivos cujos blocos já foram listados na árvore
        self.busy = False
        self._loading = False
        self._gen = 0
        self._after_refresh = None
        self._after_count = None
        self._q = queue.Queue()
        self.line_nums = []

        self._fonts()
        self._style()
        self._build()
        self._bind_keys()
        self.after(40, self._poll)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._show_engine()
        if path:
            self.after(100, lambda: self.open_file(path))
        else:
            self._empty_state()

    # -- aparência ------------------------------------------------------------
    def _fonts(self):
        fams = set(tkfont.families(self))
        mono = next((f for f in ("JetBrains Mono", "Cascadia Mono", "Consolas", "Menlo",
                                 "SF Mono", "DejaVu Sans Mono", "Liberation Mono",
                                 "Courier New") if f in fams), "TkFixedFont")
        ui = next((f for f in ("Inter", "Segoe UI", "SF Pro Text", "Helvetica Neue",
                               "Cantarell", "Noto Sans", "DejaVu Sans") if f in fams),
                  "TkDefaultFont")
        self.f_mono = tkfont.Font(self, family=mono, size=11)
        self.f_mono_b = tkfont.Font(self, family=mono, size=11, weight="bold")
        self.f_hdr = tkfont.Font(self, family=mono, size=13, weight="bold")
        self.f_ui = tkfont.Font(self, family=ui, size=10)
        self.f_ui_b = tkfont.Font(self, family=ui, size=10, weight="bold")
        self.f_small = tkfont.Font(self, family=ui, size=9)
        self.f_gutter = tkfont.Font(self, family=mono, size=9)

    def _style(self):
        s = ttk.Style(self)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure(".", background=C["bg"], foreground=C["fg"], font=self.f_ui,
                    bordercolor=C["border"], lightcolor=C["bg"], darkcolor=C["bg"])
        s.configure("Tool.TButton", background=C["bg"], relief="flat", padding=(10, 5),
                    borderwidth=0, focusthickness=0)
        s.map("Tool.TButton", background=[("active", C["panel"]), ("disabled", C["bg"])],
              foreground=[("disabled", C["muted"])])
        s.configure("Side.Treeview", background=C["panel"], fieldbackground=C["panel"],
                    foreground=C["fg"], borderwidth=0, rowheight=22, font=self.f_small)
        s.map("Side.Treeview", background=[("selected", C["sel"])],
              foreground=[("selected", C["fg"])])
        s.layout("Side.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.configure("Slim.Vertical.TScrollbar", background=C["border"], troughcolor=C["bg"],
                    borderwidth=0, arrowsize=0, gripcount=0)
        s.layout("Slim.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})], "sticky": "ns"})])
        s.configure("Horizontal.TProgressbar", background=C["accent"], troughcolor=C["panel"],
                    borderwidth=0, thickness=3)

    def _build(self):
        # barra de ferramentas
        tb = tk.Frame(self, bg=C["bg"])
        tb.pack(fill="x", padx=10, pady=(8, 4))
        self.btns = {}
        for key, txt, cmd in (("open", "Abrir", self.ask_open), ("save", "Salvar", self.save),
                              ("saveas", "Salvar como…", self.save_as), (None, None, None),
                              ("prev", "◀  Anterior", self.prev_hunk), ("next", "Próximo  ▶", self.next_hunk),
                              (None, None, None),
                              ("revert", "Desfazer bloco", self.revert_hunk),
                              ("remove", "Remover bloco", self.toggle_remove),
                              (None, None, None), ("verify", "Verificar (recountdiff)", self.verify)):
            if key is None:
                tk.Frame(tb, bg=C["border"], width=1, height=20).pack(side="left", padx=6)
                continue
            b = ttk.Button(tb, text=txt, style="Tool.TButton", command=cmd, takefocus=False)
            b.pack(side="left")
            self.btns[key] = b
        self.toolbar = tb

        self.progress = ttk.Progressbar(self, mode="determinate", style="Horizontal.TProgressbar")
        tk.Frame(self, bg=C["border"], height=1).pack(fill="x")

        body = tk.PanedWindow(self, orient="horizontal", sashwidth=4, bg=C["border"], bd=0)
        body.pack(fill="both", expand=True)

        # lateral: arquivos e blocos
        side = tk.Frame(body, bg=C["panel"])
        tk.Label(side, text="ARQUIVOS E BLOCOS", bg=C["panel"], fg=C["muted"],
                 font=self.f_small, anchor="w").pack(fill="x", padx=12, pady=(10, 4))
        tf = tk.Frame(side, bg=C["panel"])
        tf.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(tf, show="tree", style="Side.Treeview", selectmode="browse")
        tsb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview,
                            style="Slim.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=tsb.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(6, 0))
        tsb.pack(side="right", fill="y")
        self.tree.tag_configure("file", font=self.f_ui_b)
        self.tree.tag_configure("edited", foreground=C["accent"])
        self.tree.tag_configure("removed", foreground=C["muted"])
        self.tree.tag_configure("warn", foreground=C["warn"])
        self.tree.bind("<<TreeviewOpen>>", self._on_tree_open)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        body.add(side, minsize=180, width=300)

        # direita: cabeçalho + editor
        right = tk.Frame(body, bg=C["bg"])
        body.add(right, minsize=400)

        head = tk.Frame(right, bg=C["bg"])
        head.pack(fill="x", padx=16, pady=(12, 6))
        self.file_lbl = tk.Label(head, bg=C["bg"], fg=C["muted"], font=self.f_small, anchor="w")
        self.file_lbl.pack(fill="x")
        row = tk.Frame(head, bg=C["bg"])
        row.pack(fill="x", pady=(2, 0))
        self.stats = tk.Frame(row, bg=C["bg"])
        self.stats.pack(side="right")
        self.hdr_txt = tk.Text(row, height=1, width=1, bd=0, highlightthickness=0, bg=C["bg"],
                               font=self.f_hdr, wrap="none", cursor="arrow")
        self.hdr_txt.pack(side="left", fill="x", expand=True)
        self.hdr_txt.tag_configure("at", foreground=C["muted"])
        self.hdr_txt.tag_configure("old", foreground=C["del_fg"])
        self.hdr_txt.tag_configure("new", foreground=C["add_fg"])
        self.hdr_txt.tag_configure("misc", foreground=C["fg"], font=self.f_mono)
        self.chip_del = tk.Label(self.stats, bg=C["del_bg"], fg=C["del_fg"], font=self.f_ui_b, padx=8, pady=2)
        self.chip_add = tk.Label(self.stats, bg=C["add_bg"], fg=C["add_fg"], font=self.f_ui_b, padx=8, pady=2)
        self.chip_delta = tk.Label(self.stats, bg=C["panel"], fg=C["fg"], font=self.f_ui, padx=8, pady=2)
        for w in (self.chip_del, self.chip_add, self.chip_delta):
            w.pack(side="left", padx=(6, 0))
        self.note_lbl = tk.Label(head, bg=C["bg"], fg=C["warn"], font=self.f_small, anchor="w")
        self.note_lbl.pack(fill="x", pady=(2, 0))

        ed = tk.Frame(right, bg=C["bg"], highlightthickness=1, highlightbackground=C["border"])
        ed.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        self.gutter = tk.Canvas(ed, width=80, bg=C["panel"], highlightthickness=0, bd=0)
        self.gutter.pack(side="left", fill="y")
        self.text = tk.Text(ed, wrap="none", undo=True, autoseparators=True, maxundo=-1,
                            font=self.f_mono, bg=C["bg"], fg=C["fg"], bd=0, padx=8, pady=6,
                            highlightthickness=0, insertbackground=C["fg"], selectbackground=C["sel"],
                            selectforeground=C["fg"], spacing1=1, spacing3=1, tabs=(self.f_mono.measure("    "),))
        ysb = ttk.Scrollbar(ed, orient="vertical", command=self.text.yview, style="Slim.Vertical.TScrollbar")
        xsb = ttk.Scrollbar(ed, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=lambda a, b: (ysb.set(a, b), self._draw_gutter()),
                            xscrollcommand=xsb.set)
        ysb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        for tag, kw in (("ctx", {}),
                        ("del", dict(background=C["del_bg"], foreground=C["del_fg"])),
                        ("add", dict(background=C["add_bg"], foreground=C["add_fg"])),
                        ("meta", dict(foreground=C["meta"])),
                        ("bad", dict(background=C["bad_bg"], foreground=C["bad_fg"])),
                        ("blank", dict(background=C["blank_bg"]))):
            self.text.tag_configure(tag, **kw)
        self.text.tag_configure("pfx", font=self.f_mono_b)
        self.text.tag_raise("sel")
        self.text.bind("<<Modified>>", self._on_modified)
        self.text.bind("<Configure>", lambda e: self._draw_gutter())

        # barra de status
        tk.Frame(self, bg=C["border"], height=1).pack(fill="x", side="bottom")
        sb = tk.Frame(self, bg=C["panel"])
        sb.pack(fill="x", side="bottom")
        self.status = tk.Label(sb, bg=C["panel"], fg=C["muted"], font=self.f_small, anchor="w")
        self.status.pack(side="left", fill="x", expand=True, padx=12, pady=4)
        self.engine_lbl = tk.Label(sb, bg=C["panel"], fg=C["muted"], font=self.f_small)
        self.engine_lbl.pack(side="right", padx=(0, 12))
        self.pos_lbl = tk.Label(sb, bg=C["panel"], fg=C["muted"], font=self.f_small)
        self.pos_lbl.pack(side="right", padx=12)

    def _bind_keys(self):
        mods = ["Control"] + (["Command"] if sys.platform == "darwin" else [])

        def both(seq, fn):  # no Text, "break" impede o comportamento padrão (ex.: Ctrl+O = nova linha)
            self.bind_all(seq, lambda e: (fn(), "break")[1])
            self.text.bind(seq, lambda e: (fn(), "break")[1])
        for m in mods:
            both(f"<{m}-o>", self.ask_open)
            both(f"<{m}-s>", self.save)
            both(f"<{m}-S>", self.save_as)
            both(f"<{m}-g>", self.goto)
            both(f"<{m}-Next>", self.next_hunk)
            both(f"<{m}-Prior>", self.prev_hunk)
            self.text.bind(f"<{m}-Key-1>", lambda e: self.set_prefix(" "))
            self.text.bind(f"<{m}-Key-2>", lambda e: self.set_prefix("-"))
            self.text.bind(f"<{m}-Key-3>", lambda e: self.set_prefix("+"))
            self.text.bind(f"<{m}-y>", lambda e: self._redo())
            self.text.bind(f"<{m}-Z>", lambda e: self._redo())
        both("<Alt-Down>", self.next_hunk)
        both("<Alt-Up>", self.prev_hunk)
        both("<F1>", self.help)

    def _show_engine(self):
        if self.rc.available:
            ver = self.rc.version.split("version")[-1].strip()
            self.engine_lbl.config(text="● recountdiff (patchutils %s)" % ver, fg=C["add_fg"])
            self.btns["verify"].state(["!disabled"])
        else:
            self.engine_lbl.config(text="● recountdiff não encontrado — contagem interna",
                                   fg=C["warn"])
            self.btns["verify"].state(["disabled"])

    def _empty_state(self):
        self._set_text("", editable=False)
        self.file_lbl.config(text="")
        self._set_header_text(None)
        self.note_lbl.config(text="")
        for w in (self.chip_del, self.chip_add, self.chip_delta):
            w.config(text="")
        self.status.config(text="Abra um arquivo .diff ou .patch (Ctrl+O).")
        self.pos_lbl.config(text="")
        self._update_buttons()

    # -- utilidades de thread -----------------------------------------------
    def _poll(self):
        try:
            while True:
                fn, args = self._q.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        self.after(40, self._poll)

    def _main(self, fn, *args):
        self._q.put((fn, args))

    def _progress(self, done, total):
        self._main(self._set_progress, done, total)

    def _set_progress(self, done, total):
        if not self.progress.winfo_ismapped():
            self.progress.pack(fill="x", after=self.toolbar)
        self.progress["maximum"] = max(total, 1)
        self.progress["value"] = done

    def _hide_progress(self):
        self.progress.pack_forget()

    def _set_busy(self, busy, msg=""):
        self.busy = busy
        self.text.config(state="disabled" if busy or self.cur is None else "normal")
        if msg:
            self.status.config(text=msg)
        self._update_buttons()
        if not busy:
            self._hide_progress()

    def _update_buttons(self):
        has = self.index is not None and len(self.index) > 0 and not self.busy
        for k in ("save", "saveas", "prev", "next", "revert", "remove"):
            self.btns[k].state(["!disabled"] if has else ["disabled"])
        self.btns["open"].state(["disabled"] if self.busy else ["!disabled"])
        self.btns["verify"].state(["!disabled"] if (has and self.rc.available) else ["disabled"])
        if self.cur is not None:
            self.btns["remove"].config(text="Restaurar bloco" if self.cur.removed else "Remover bloco")

    # -- abrir ----------------------------------------------------------------
    def ask_open(self):
        if self.busy or not self._confirm_discard():
            return
        p = filedialog.askopenfilename(title="Abrir diff", filetypes=[
            ("Diffs e patches", "*.diff *.patch *.debdiff"), ("Todos os arquivos", "*")])
        if p:
            self.open_file(p)

    def open_file(self, path, keep_pos=None, after=None):
        path = os.path.abspath(path)
        idx = DiffIndex(path)
        self._set_busy(True, "Indexando %s…" % os.path.basename(path))

        def work():
            try:
                idx.build(progress=self._progress)
                self._main(self._opened, idx, keep_pos, after)
            except Exception as e:  # noqa
                self._main(self._open_failed, e)
        threading.Thread(target=work, daemon=True).start()

    def _open_failed(self, e):
        self._set_busy(False)
        messagebox.showerror("Erro ao abrir", str(e), parent=self)

    def _opened(self, idx, keep_pos, after=None):
        self.index = idx
        self.edits.clear()
        self.hdr_cache.clear()
        self.populated.clear()
        self.cur = None
        self.tree.delete(*self.tree.get_children())
        for fi, (name, _s, _first, n) in enumerate(idx.files):
            if n:
                self.tree.insert("", "end", iid="f%d" % fi, text="%s   (%d)" % (name, n),
                                 tags=("file",), open=False)
                self.tree.insert("f%d" % fi, "end", iid="d%d" % fi, text="…")
        self._set_busy(False)
        self._update_title()
        n = len(idx)
        if n == 0:
            self._empty_state()
            self.status.config(text="Nenhum bloco @@ encontrado em %s." % os.path.basename(idx.path))
            return
        self.status.config(text="%s · %d arquivo(s), %d bloco(s) · %.1f KiB" % (
            idx.path, sum(1 for f in idx.files if f[3]), n, idx.size / 1024))
        self.load_hunk(min(keep_pos or 0, n - 1))
        if after:
            self.after_idle(after)

    # -- árvore ---------------------------------------------------------------
    def _populate(self, fi):
        if fi in self.populated:
            return
        self.populated.add(fi)
        iid = "f%d" % fi
        if self.tree.exists("d%d" % fi):
            self.tree.delete("d%d" % fi)
        _name, _s, first, n = self.index.files[fi]
        with open(self.index.path, "rb") as f:
            for i in range(first, first + n):
                self.tree.insert(iid, "end", iid="h%d" % i, text="")
                self._tree_label(i, f)

    def _tree_label(self, i, f=None):
        iid = "h%d" % i
        if not self.tree.exists(iid):
            return
        st = self.edits.get(i) if (self.cur is None or self.cur.idx != i) else self.cur
        if st is not None and st.counts is not None:
            o, n = self._starts_for(i, st.counts)
            label = format_header(o, st.counts[0], n, st.counts[1]).decode()
        else:
            label = self.index.read_header(i, f).split(b" @@")[0].decode("ascii", "replace") + " @@"
        mark, tags = "   ", ()
        if st is not None and st.needs_save:
            if st.effectively_removed:
                mark, tags = "✕  ", ("removed",)
            elif st.hdr_bad and not st.modified:
                mark, tags = "⚠  ", ("warn",)
            else:
                mark, tags = "●  ", ("edited",)
        self.tree.item(iid, text="%s#%d  %s" % (mark, i + 1, label), tags=tags)

    def _on_tree_open(self, _e):
        sel = self.tree.focus()
        if sel.startswith("f"):
            self._populate(int(sel[1:]))

    def _on_tree_select(self, _e):
        if self._loading:
            return
        sel = self.tree.selection()
        if sel and sel[0].startswith("h"):
            i = int(sel[0][1:])
            if self.cur is None or self.cur.idx != i:
                self.load_hunk(i)
        elif sel and sel[0].startswith("f"):
            fi = int(sel[0][1:])
            self.load_hunk(self.index.files[fi][2])

    def _select_in_tree(self, i):
        fi = self.index.h_file[i]
        self._populate(fi)
        self._loading = True
        try:
            self.tree.item("f%d" % fi, open=True)
            self.tree.selection_set("h%d" % i)
            self.tree.focus("h%d" % i)
            self.tree.see("h%d" % i)
        finally:
            self.after_idle(lambda: setattr(self, "_loading", False))

    # -- carregar / guardar bloco --------------------------------------------
    def _stash_current(self):
        """Guarda o bloco atual em self.edits se ele foi alterado (senão, descarta)."""
        if self.cur is None:
            return
        self.cur.text = self.text.get("1.0", "end-1c")
        if self.cur.needs_save:
            self.edits[self.cur.idx] = self.cur
        else:
            self.edits.pop(self.cur.idx, None)

    def load_hunk(self, i):
        if self.index is None or not (0 <= i < len(self.index)):
            return
        if self.index.changed_on_disk():
            if messagebox.askyesno("Arquivo alterado",
                                   "O arquivo foi modificado fora do editor. Reabrir? "
                                   "(edições não salvas serão perdidas)", parent=self):
                self.open_file(self.index.path, keep_pos=i)
            return
        self._stash_current()
        prev = self.cur.idx if self.cur else None
        if i in self.edits:
            st = self.edits[i]
        else:
            st = HunkState(i, *self.index.read_hunk(i))
        self.cur = st
        self._loading = True
        self._set_text(st.text, editable=not self.busy)
        self._loading = False
        name = self.index.files[self.index.h_file[i]][0]
        self.file_lbl.config(text=name)
        self.pos_lbl.config(text="bloco %d de %d" % (i + 1, len(self.index)))
        self._refresh(recount_now=True)
        self._select_in_tree(i)
        if prev is not None:
            self._tree_label(prev)
        self._update_buttons()
        self.text.focus_set()

    def _set_text(self, s, editable=True):
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", s)
        self.text.edit_reset()
        self.text.edit_modified(False)
        self.text.mark_set("insert", "1.0")
        self.text.see("1.0")
        self.text.config(state="normal" if editable else "disabled")

    # -- edição ao vivo -------------------------------------------------------
    def _on_modified(self, _e=None):
        if not self.text.edit_modified():
            return
        self.text.edit_modified(False)
        if self._loading or self.cur is None:
            return
        if self._after_refresh:
            self.after_cancel(self._after_refresh)
        self._after_refresh = self.after(60, self._refresh)

    def _refresh(self, recount_now=False):
        """Recolore, reconta (contagem interna instantânea) e agenda o recountdiff."""
        self._after_refresh = None
        st = self.cur
        if st is None:
            return
        st.text = self.text.get("1.0", "end-1c")
        lines = st.lines()
        self._highlight(st.text.split("\n"))
        oc, nc, bad = py_count(lines)
        self._apply_counts(oc, nc, bad, engine="interna")
        if self.rc.available and lines and not bad:
            self._gen += 1
            gen = self._gen
            if self._after_count:
                self.after_cancel(self._after_count)
            delay = 0 if recount_now else 250

            def go():
                self._after_count = None

                def work():
                    try:
                        r = self.rc.count(lines)
                        self._main(self._rc_result, gen, st, r, None)
                    except Exception as e:  # noqa
                        self._main(self._rc_result, gen, st, None, e)
                threading.Thread(target=work, daemon=True).start()
            self._after_count = self.after(delay, go)

    def _rc_result(self, gen, st, r, err):
        if gen != self._gen or st is not self.cur:
            return
        if err is not None:
            self.status.config(text="recountdiff falhou (%s); usando contagem interna." % err)
            return
        oc, nc = r
        _o, _n, bad = py_count(st.lines())
        self._apply_counts(oc, nc, bad, engine="recountdiff")

    def _file_headers(self, fi):
        """Metadados (old_start, old_count, new_count) de todos os blocos de um arquivo."""
        if fi not in self.hdr_cache:
            _name, _s, first, n = self.index.files[fi]
            out = []
            with open(self.index.path, "rb") as f:
                for i in range(first, first + n):
                    h = parse_header(self.index.read_header(i, f))
                    out.append((h[0], h[1], h[3]))
            self.hdr_cache[fi] = out
        return self.hdr_cache[fi]

    def _offset_before(self, i):
        fi = self.index.h_file[i]
        first = self.index.files[fi][2]
        hdrs = self._file_headers(fi)
        off = 0
        for j in range(first, i):
            st = self.cur if (self.cur is not None and self.cur.idx == j) else self.edits.get(j)
            if st is not None and st.effectively_removed:
                continue
            if st is not None and st.counts is not None:
                oc, nc = st.counts
            else:
                _o, oc, nc = hdrs[j - first]
            off += nc - oc
        return off

    def _starts_for(self, i, counts):
        fi = self.index.h_file[i]
        o0, oc0, _ = self._file_headers(fi)[i - self.index.files[fi][2]]
        return recount_starts(o0, oc0, counts[0], counts[1], self._offset_before(i))

    def _apply_counts(self, oc, nc, bad, engine):
        st = self.cur
        st.counts = (oc, nc)
        o, n = self._starts_for(st.idx, st.counts)
        h0 = st.hdr
        st.hdr_bad = (h0[1], h0[3]) != (oc, nc) or (h0[0], h0[2]) != (o, n)
        self._set_header_text((o, oc, n, nc, h0[4]))
        self.chip_del.config(text="antigo %d" % oc)
        self.chip_add.config(text="novo %d" % nc)
        d = nc - oc
        self.chip_delta.config(text="Δ %+d · %s" % (d, engine))
        notes = []
        if st.effectively_removed:
            notes.append("Bloco marcado para remoção — não será gravado.")
        elif st.hdr_bad and not st.modified:
            notes.append("O cabeçalho original estava incorreto (%s); será corrigido ao salvar."
                         % format_header(h0[0], h0[1], h0[2], h0[3]).decode())
        if bad:
            notes.append("Linha(s) %s sem prefixo válido (espaço, +, - ou \\)."
                         % ", ".join(str(b + 1) for b in bad[:8]) + (" …" if len(bad) > 8 else ""))
        self.note_lbl.config(text="   ".join(notes), fg=C["bad_fg"] if bad else C["warn"])
        self._compute_line_nums(o, oc, n, nc)
        self._draw_gutter()
        self._update_title()
        if st.needs_save:
            self.edits[st.idx] = st
        else:
            self.edits.pop(st.idx, None)
        self._tree_label(st.idx)
        # blocos seguintes do mesmo arquivo mudam de +linha_nova: atualiza os rótulos visíveis
        fi = self.index.h_file[st.idx]
        if fi in self.populated:
            first, cnt = self.index.files[fi][2], self.index.files[fi][3]
            for j in range(st.idx + 1, min(first + cnt, st.idx + 200)):
                if j in self.edits:
                    self._tree_label(j)

    def _set_header_text(self, h):
        t = self.hdr_txt
        t.config(state="normal")
        t.delete("1.0", "end")
        if h:
            o, oc, n, nc, misc = h
            t.insert("end", "@@ ", "at")
            t.insert("end", "-%d" % o + (",%d" % oc if oc != 1 else ""), "old")
            t.insert("end", " ")
            t.insert("end", "+%d" % n + (",%d" % nc if nc != 1 else ""), "new")
            t.insert("end", " @@", "at")
            if misc:
                t.insert("end", misc.decode("utf-8", "replace"), "misc")
        t.config(state="disabled")

    def _highlight(self, lines):
        tx = self.text
        for tag in ("ctx", "del", "add", "meta", "bad", "blank", "pfx"):
            tx.tag_remove(tag, "1.0", "end")
        n = len(lines)
        while n and lines[n - 1] == "":
            n -= 1  # linhas vazias finais são ignoradas
        for i, l in enumerate(lines[:n], 1):
            k = "blank" if l == "" else classify(l)
            tx.tag_add(k, "%d.0" % i, "%d.0" % (i + 1))
            if k in ("del", "add"):
                tx.tag_add("pfx", "%d.0" % i, "%d.1" % i)

    def _compute_line_nums(self, o, oc, n, nc):
        ol = o if oc else o + 1
        nl = n if nc else n + 1
        res = []
        for l in self.cur.lines():
            k = classify(l)
            if k == "ctx":
                res.append((ol, nl))
                ol += 1
                nl += 1
            elif k == "del":
                res.append((ol, ""))
                ol += 1
            elif k == "add":
                res.append(("", nl))
                nl += 1
            else:
                res.append(("", ""))
        self.line_nums = res
        w = max(len(str(ol)), len(str(nl)), 3)
        self.gutter.config(width=self.f_gutter.measure("0" * (2 * w)) + 28)

    def _draw_gutter(self):
        g = self.gutter
        g.delete("all")
        if self.cur is None:
            return
        width = int(g.cget("width"))
        mid = width // 2
        g.create_line(mid, 0, mid, g.winfo_height(), fill=C["border"])
        idx = self.text.index("@0,0")
        last = None
        while idx != last:
            dl = self.text.dlineinfo(idx)
            if dl is None:
                break
            ln = int(idx.split(".")[0])
            if ln - 1 < len(self.line_nums):
                a, b = self.line_nums[ln - 1]
                y = dl[1] + dl[3] // 2
                g.create_text(mid - 6, y, anchor="e", text=a, font=self.f_gutter,
                              fill=C["del_fg"] if a != "" and b == "" else C["muted"])
                g.create_text(width - 8, y, anchor="e", text=b, font=self.f_gutter,
                              fill=C["add_fg"] if b != "" and a == "" else C["muted"])
            last = idx
            idx = self.text.index("%s+1line" % idx)

    # -- operações de linha ----------------------------------------------------
    def set_prefix(self, ch):
        if self.cur is None or self.busy:
            return "break"
        tx = self.text
        try:
            a = int(tx.index("sel.first").split(".")[0])
            b_idx = tx.index("sel.last")
            b = int(b_idx.split(".")[0])
            if b_idx.endswith(".0") and b > a:
                b -= 1
        except tk.TclError:
            a = b = int(tx.index("insert").split(".")[0])
        tx.edit_separator()
        for ln in range(a, b + 1):
            first = tx.get("%d.0" % ln, "%d.1" % ln)
            if first in (" ", "+", "-"):
                tx.delete("%d.0" % ln, "%d.1" % ln)
            tx.insert("%d.0" % ln, ch)
        tx.edit_separator()
        return "break"

    def _redo(self):
        try:
            self.text.edit_redo()
        except tk.TclError:
            pass
        return "break"

    def revert_hunk(self):
        if self.cur is None or self.busy:
            return
        st = self.cur
        st.removed = False
        self._loading = True
        self._set_text(st.orig_text)
        self._loading = False
        self._refresh(recount_now=True)
        self._update_buttons()

    def toggle_remove(self):
        if self.cur is None or self.busy:
            return
        self.cur.removed = not self.cur.removed
        self._refresh(recount_now=True)
        self._update_buttons()

    # -- navegação ------------------------------------------------------------
    def next_hunk(self):
        if self.cur is not None and not self.busy:
            self.load_hunk(self.cur.idx + 1)

    def prev_hunk(self):
        if self.cur is not None and not self.busy:
            self.load_hunk(self.cur.idx - 1)

    def goto(self):
        if self.index is None or self.busy or not len(self.index):
            return
        n = simpledialog.askinteger("Ir para", "Número do bloco (1–%d):" % len(self.index),
                                    parent=self, minvalue=1, maxvalue=len(self.index))
        if n:
            self.load_hunk(n - 1)

    # -- salvar ---------------------------------------------------------------
    def _pending(self):
        self._stash_current()
        return {i: s for i, s in self.edits.items() if s.needs_save}

    def save(self):
        if self.index is not None and not self.busy:
            self._save_to(self.index.path)

    def save_as(self):
        if self.index is None or self.busy:
            return
        p = filedialog.asksaveasfilename(title="Salvar diff como", parent=self,
                                         initialfile=os.path.basename(self.index.path),
                                         defaultextension=".diff")
        if p:
            self._save_to(p)

    def _save_to(self, target, then=None):
        edits = self._pending()
        same = os.path.abspath(target) == self.index.path
        if not edits and same:
            self.status.config(text="Nada a salvar.")
            if then:
                then()
            return
        bad = [i + 1 for i, s in sorted(edits.items())
               if not s.effectively_removed and py_count(s.lines())[2]]
        if bad:
            messagebox.showerror("Linhas inválidas", "Corrija as linhas sem prefixo nos blocos: "
                                 + ", ".join(map(str, bad[:20])), parent=self)
            self.load_hunk(bad[0] - 1)
            return
        if self.index.changed_on_disk():
            messagebox.showerror("Arquivo alterado", "O arquivo original mudou no disco desde que "
                                 "foi aberto. Salve com outro nome.", parent=self)
            return
        cur_idx = self.cur.idx if self.cur else 0
        removed_before = sum(1 for i, s in edits.items() if s.effectively_removed and i < cur_idx)
        self._set_busy(True, "Salvando…")

        def work():
            try:
                counts = {}
                for i, s in edits.items():
                    if s.effectively_removed:
                        continue
                    ln = s.lines()
                    counts[i] = self.rc.count(ln) if self.rc.available else py_count(ln)[:2]
                d = os.path.dirname(os.path.abspath(target)) or "."
                fd, tmp = tempfile.mkstemp(prefix=".hunkedit-", suffix=".tmp", dir=d)
                os.close(fd)
                try:
                    write_patch(self.index, edits, counts, tmp, progress=self._progress)
                    if os.path.exists(target):
                        try:
                            shutil.copymode(target, tmp)
                        except OSError:
                            pass
                    os.replace(tmp, target)
                except BaseException:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                    raise
                self._main(self._saved, target, cur_idx - removed_before, len(edits), then)
            except Exception as e:  # noqa
                self._main(self._save_failed, e)
        threading.Thread(target=work, daemon=True).start()

    def _save_failed(self, e):
        self._set_busy(False)
        messagebox.showerror("Erro ao salvar", str(e), parent=self)

    def _saved(self, target, pos, n, then):
        self.edits.clear()
        self.cur = None
        self.status.config(text="Salvo: %s (%d bloco(s) alterado(s))." % (target, n))
        if then == self.destroy:
            self._set_busy(False)
            self.destroy()
            return
        self.open_file(target, keep_pos=max(pos, 0), after=then)

    # -- verificar ------------------------------------------------------------
    def verify(self):
        if self.index is None or self.busy or not self.rc.available:
            return
        if self._pending():
            if not messagebox.askyesno("Verificar", "A verificação usa o arquivo em disco. "
                                       "Salvar as alterações antes?", parent=self):
                return
            self._save_to(self.index.path, then=self.verify)
            return
        path = self.index.path
        self._set_busy(True, "Verificando com recountdiff…")

        def work():
            try:
                r = self.rc.verify_file(path)
                self._main(self._verified, r)
            except Exception as e:  # noqa
                self._main(self._save_failed, e)
        threading.Thread(target=work, daemon=True).start()

    def _verified(self, r):
        self._set_busy(False)
        hdr, first, other = r
        if hdr == 0 and other == 0:
            messagebox.showinfo("recountdiff", "Todos os cabeçalhos @@ conferem com o recountdiff.",
                                parent=self)
        else:
            messagebox.showwarning("recountdiff", "O recountdiff alteraria %d cabeçalho(s) e %d outra(s) "
                                   "linha(s). Primeira divergência na linha %s do arquivo."
                                   % (hdr, other, first), parent=self)

    # -- diversos -------------------------------------------------------------
    def _update_title(self):
        if self.index is None:
            self.title("Editor de hunks")
            return
        dirty = bool(self.edits) or (self.cur is not None and self.cur.needs_save)
        self.title("%s%s — Editor de hunks" % ("● " if dirty else "", os.path.basename(self.index.path)))

    def _confirm_discard(self):
        if self.index is None or not self._pending():
            return True
        r = messagebox.askyesnocancel("Alterações não salvas", "Salvar as alterações antes?", parent=self)
        if r is None:
            return False
        if r:
            self._save_to(self.index.path, then=self.ask_open)
            return False
        return True

    def on_close(self):
        if self.busy:
            return
        if self.index is not None and self._pending():
            r = messagebox.askyesnocancel("Alterações não salvas", "Salvar antes de sair?", parent=self)
            if r is None:
                return
            if r:
                self._save_to(self.index.path, then=self.destroy)
                return
        self.destroy()

    def help(self):
        messagebox.showinfo("Atalhos", (
            "Ctrl+O abrir · Ctrl+S salvar · Ctrl+Shift+S salvar como\n"
            "Alt+↓ / Alt+↑  próximo / anterior (ou Ctrl+PgDn / Ctrl+PgUp)\n"
            "Ctrl+G  ir para o bloco nº\n"
            "Ctrl+1  linha(s) → contexto ( )\n"
            "Ctrl+2  linha(s) → remoção (-)\n"
            "Ctrl+3  linha(s) → adição (+)\n"
            "Ctrl+Z / Ctrl+Y  desfazer / refazer\n\n"
            "Para desistir de uma adição: apague a linha '+'.\n"
            "Para desistir de uma remoção: troque '-' por espaço (Ctrl+1).\n"
            "O cabeçalho @@ é recalculado sozinho; linhas vazias viram ' ' ao salvar."), parent=self)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Editor GUI de .diff bloco a bloco (patchutils/recountdiff).")
    ap.add_argument("arquivo", nargs="?", help="arquivo .diff/.patch a abrir")
    ap.add_argument("--recountdiff", metavar="CAMINHO", help="caminho do recountdiff do patchutils")
    a = ap.parse_args(argv)
    if tk is None:
        sys.exit("Tkinter não está disponível neste Python (Debian/Ubuntu: sudo apt install python3-tk).")
    app = HunkEditor(a.arquivo, a.recountdiff)
    app.mainloop()


if __name__ == "__main__":
    main()
