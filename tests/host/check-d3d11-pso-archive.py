#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 tutlouise
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""A Direct3D 11 game's compiled pipelines are kept across sessions
(build/dxmt-patches/0003-d3d11-pipeline-archive.patch).

winemetal keeps the pipelines it creates in Metal binary archives of its own
once a folder is named (MadeiraCtl op 11); only madeira-d3d12 named one, so a
Direct3D 11 game compiled again whatever Metal's own cache had lost, and the
draw waited. The patched D3D11CoreCreateDevice names a folder per program at
the first device.

Checks the patch's text, that every dxmt patch applies in order on the pinned
dxmt, and then compiles MadeiraCfgInt / MadeiraD3D11PipelineArchive out of the
patched source against fakes (MadeiraCtl, the Windows calls) and runs them:
- a folder LOCALAPPDATA\\Madeira\\PipelineArchive\\d3d11-<program>-<hash> is
  made and named once, however many devices the game creates;
- the hash ignores the path's case; odd characters in the name become _ and a
  long name is cut;
- madeira.cfg d3d11-pso-archive = 0, or pso-archive = 1 (madeira-d3d12 names
  its own), names nothing;
- no LOCALAPPDATA, or no unix name for the folder, names nothing; a refused
  name is said in the log.
"""
from pathlib import Path
import os, re, shutil, subprocess, sys, tempfile

root = Path(__file__).resolve().parents[2]
patches = root / 'build/dxmt-patches'
patch = (patches / '0003-d3d11-pipeline-archive.patch').read_text(encoding='utf-8')
catalog = (root / 'app/Madeira/ConfigCatalog.generated.swift').read_text(encoding='utf-8')
gen = (root / 'build/tools/gen-config-catalog.py').read_text(encoding='utf-8')
failures = 0


def check(condition, label):
    global failures
    print(('PASS: ' if condition else 'FAIL: ') + label)
    if not condition:
        failures += 1


files = sorted(l.split(' b/')[-1] for l in patch.splitlines() if l.startswith('diff --git'))
check(files == ['src/d3d11/d3d11.cpp'], 'touches src/d3d11/d3d11.cpp only')
removed = [l[1:] for l in patch.splitlines() if l.startswith('-') and not l.startswith('---')]
check(removed == [], 'removes nothing')
added = '\n'.join(l[1:] for l in patch.splitlines() if l.startswith('+') and not l.startswith('+++'))
check('MadeiraCfgInt("d3d11-pso-archive", 1) <= 0 || MadeiraCfgInt("pso-archive", 0) > 0' in added,
      'on by default; d3d11-pso-archive = 0 or pso-archive = 1 leaves it alone')
check('#if !defined(DXMT_NATIVE) && !defined(__i386__)' in added, 'not in the native or 32-bit builds')
check('ConfigOption(key: "d3d11-pso-archive"' in catalog and '"d3d11-pso-archive": {' in gen,
      'catalog lists d3d11-pso-archive')

HARNESS = r'''
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cwchar>
#include <iostream>
#include <mutex>
#include <sstream>
#include <string>
#include <vector>
typedef wchar_t WCHAR;
typedef const wchar_t *LPCWSTR;
typedef unsigned long DWORD;
typedef void *HMODULE;
typedef void *HANDLE;
#define MAX_PATH 260
#define CDECL
#define _snwprintf swprintf
struct madeira_ctl_args { uint32_t op; uint32_t ret; uint64_t ptr; uint64_t len; char name[160]; };
static int op11_calls = 0;
static std::string op11_path;
static std::vector<std::wstring> made;
static std::string last_log;
static void MadeiraCtl(madeira_ctl_args *a) {
  if (a->op == 2) {
    std::string env = "FAKE_CFG_" + std::string(a->name);
    for (auto &c : env) if (c == '-') c = '_';
    const char *v = std::getenv(env.c_str());
    if (v) { std::snprintf((char *)(uintptr_t)a->ptr, a->len, "%s", v); a->ret = 1; }
    return;
  }
  if (a->op == 11) {
    op11_calls++;
    op11_path = (const char *)(uintptr_t)a->ptr;
    const char *r = std::getenv("FAKE_OP11_RET");
    a->ret = r ? (uint32_t)std::atoi(r) : 1u;
  }
}
static std::wstring widen(const char *s) { std::wstring w; for (; *s; s++) w += (wchar_t)(unsigned char)*s; return w; }
static DWORD GetModuleFileNameW(HMODULE, WCHAR *buf, DWORD n) {
  std::wstring w = widen(std::getenv("FAKE_EXE"));
  if (w.size() >= n) return n;
  wcscpy(buf, w.c_str());
  return (DWORD)w.size();
}
static DWORD GetEnvironmentVariableW(LPCWSTR name, WCHAR *buf, DWORD n) {
  const char *v = std::wstring(name) == L"LOCALAPPDATA" ? std::getenv("FAKE_LOCALAPPDATA") : nullptr;
  if (!v) return 0;
  std::wstring w = widen(v);
  if (w.size() >= n) return (DWORD)w.size() + 1;
  wcscpy(buf, w.c_str());
  return (DWORD)w.size();
}
static int CreateDirectoryW(LPCWSTR p, void *) { made.push_back(p); return 1; }
static char *fake_unix_name(LPCWSTR p) {
  if (std::getenv("FAKE_NO_UNIX")) return nullptr;
  std::string s = "/prefix/drive_c";
  for (const wchar_t *q = p + 2; *q; q++) s += *q == L'\\' ? '/' : (char)*q;
  char *r = (char *)std::malloc(s.size() + 1);
  std::memcpy(r, s.c_str(), s.size() + 1);
  return r;
}
static HMODULE GetModuleHandleW(LPCWSTR) { return (HMODULE)1; }
static void *GetProcAddress(HMODULE, const char *name) {
  return std::string(name) == "wine_get_unix_file_name" ? (void *)&fake_unix_name : nullptr;
}
static HANDLE GetProcessHeap() { return nullptr; }
static int HeapFree(HANDLE, DWORD, void *p) { std::free(p); return 1; }
namespace dxmt {
namespace str {
template <typename... A> std::string format(A &&...a) { std::ostringstream o; (o << ... << a); return o.str(); }
}
struct Logger { static void err(const std::string &s) { last_log = s; std::cerr << s << "\n"; } };
@BLOCK@
}  // namespace dxmt
int main() {
  dxmt::MadeiraD3D11PipelineArchive();
  dxmt::MadeiraD3D11PipelineArchive();
  std::printf("op11=%d\npath=%s\nmade=%zu\nlog=%s\n", op11_calls, op11_path.c_str(), made.size(), last_log.c_str());
  return 0;
}
'''

EXE = r'C:\Program Files (x86)\Steam\steamapps\common\Deep Rock Galactic\FSD\Binaries\Win64\FSD-Win64-Shipping.exe'
LAD = r'C:\users\steamuser\AppData\Local'


def fnv(path):
    h = 0xcbf29ce484222325
    for ch in path:
        c = ord(ch) + 32 if 'A' <= ch <= 'Z' else ord(ch)
        h = ((h ^ c) * 0x100000001b3) & 0xFFFFFFFFFFFFFFFF
    return '%016x' % h


def run(binary, **env):
    full = {k: v for k, v in os.environ.items() if not k.startswith('FAKE_')}
    full.update({'FAKE_EXE': EXE, 'FAKE_LOCALAPPDATA': LAD})
    for k, v in env.items():
        if v is None:
            full.pop(k, None)
        else:
            full[k] = v
    out = subprocess.run([str(binary)], capture_output=True, text=True, env=full)
    if out.returncode != 0:
        print(out.stdout + out.stderr)
        return None
    return dict(l.split('=', 1) for l in out.stdout.splitlines() if '=' in l)


def scenarios(binary, name):
    base = '/prefix/drive_c/users/steamuser/AppData/Local/Madeira/PipelineArchive/'
    r = run(binary)
    check(r is not None and r['op11'] == '1' and r['path'] == base + 'd3d11-FSD-Win64-Shipping-' + fnv(EXE)
          and r['made'] == '3' and 'kept in ' + base in r['log'],
          name + ': names LOCALAPPDATA\\Madeira\\PipelineArchive\\d3d11-<program>-<hash> once for two devices')
    r2 = run(binary, FAKE_EXE=EXE.upper())
    check(r2 is not None and r2['path'] == base + 'd3d11-FSD-WIN64-SHIPPING-' + fnv(EXE),
          name + ': the hash ignores the path\'s case')
    r = run(binary, FAKE_EXE=r'C:\Games\My Game (v2).exe')
    check(r is not None and r['path'] == base + 'd3d11-My_Game__v2_-' + fnv(r'C:\Games\My Game (v2).exe'),
          name + ': odd characters in the program\'s name become _')
    long_exe = 'C:\\Games\\' + 'A' * 70 + '.exe'
    r = run(binary, FAKE_EXE=long_exe)
    check(r is not None and r['path'] == base + 'd3d11-' + 'A' * 48 + '-' + fnv(long_exe),
          name + ': a long name is cut at 48 characters')
    r = run(binary, FAKE_CFG_d3d11_pso_archive='0')
    check(r is not None and r['op11'] == '0' and r['made'] == '0', name + ': d3d11-pso-archive = 0 names nothing')
    r = run(binary, FAKE_CFG_pso_archive='1')
    check(r is not None and r['op11'] == '0', name + ': pso-archive = 1 is left to madeira-d3d12')
    r = run(binary, FAKE_LOCALAPPDATA=None)
    check(r is not None and r['op11'] == '0' and r['made'] == '0', name + ': no LOCALAPPDATA names nothing')
    r = run(binary, FAKE_NO_UNIX='1')
    check(r is not None and r['op11'] == '0' and 'no unix name' in r['log'],
          name + ': a folder with no unix name names nothing and says so')
    r = run(binary, FAKE_OP11_RET='0')
    check(r is not None and r['op11'] == '1' and 'took no folder' in r['log'],
          name + ': a folder winemetal refuses is said in the log')


def build(folder, text):
    src = folder / 'archive.cpp'
    src.write_text(text)
    cxx = shutil.which('c++') or shutil.which('clang++') or shutil.which('g++')
    flags = ['-std=c++20', '-O1', '-g', '-Wall', '-Wextra', '-Werror', '-Wno-unused-function']
    if sys.platform != 'win32':
        flags += ['-fsanitize=address,undefined', '-fno-sanitize-recover=all', '-pthread']
    out = subprocess.run([cxx, *flags, str(src), '-o', str(folder / 'archive')], capture_output=True, text=True)
    if out.returncode != 0:
        print(out.stdout + out.stderr)
        return None
    return folder / 'archive'


def harness_text(source):
    start = source.index('#if !defined(DXMT_NATIVE) && !defined(__i386__)\n/* Madeira (build/dxmt-patches/0003')
    body = source[source.index('\n', start) + 1:]
    return HARNESS.replace('@BLOCK@', body[:body.index('\n#endif\n')])


source_override = os.environ.get('CHECK_PSO_ARCHIVE_SOURCE')   # a patched d3d11.cpp, without the submodule
dxmt = root / 'dxmt'
if source_override:
    with tempfile.TemporaryDirectory() as tmp:
        binary = build(Path(tmp), harness_text(Path(source_override).read_text(encoding='utf-8')))
        check(binary is not None, 'the patched helpers compile against the fakes')
        if binary:
            scenarios(binary, 'given source')
elif not (dxmt / 'src/d3d11/d3d11.cpp').exists() or not shutil.which('git'):
    print('SKIP: dxmt submodule not checked out, patch not applied or run')
else:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / 'dxmt'
        subprocess.run(['git', 'worktree', 'add', '--detach', '-q', str(work), 'HEAD'], cwd=dxmt, check=True)
        try:
            ok = True
            for p in sorted(patches.glob('*.patch')):
                if subprocess.run(['git', 'apply', '--reverse', '--check', str(p)], cwd=work,
                                  capture_output=True).returncode == 0:
                    continue
                r = subprocess.run(['git', 'apply', str(p)], cwd=work, capture_output=True, text=True)
                if r.returncode != 0:
                    print(r.stderr)
                    ok = False
                    break
            check(ok, 'every dxmt patch applies in order on the pinned dxmt')
            if ok:
                source = (work / 'src/d3d11/d3d11.cpp').read_text(encoding='utf-8')
                call = source.index('  MadeiraD3D11PipelineArchive();\n')
                check(source.index('MadeiraD3D11PipelineArchive();', call) < source.index('CreateD3D11Device(', call),
                      'D3D11CoreCreateDevice names the folder before it creates the device')
                binary = build(Path(tmp), harness_text(source))
                check(binary is not None, 'the patched helpers compile against the fakes')
                if binary:
                    scenarios(binary, 'patched dxmt')
        finally:
            subprocess.run(['git', 'worktree', 'remove', '--force', str(work)], cwd=dxmt, capture_output=True)

print('PASS' if failures == 0 else 'FAILED (%d)' % failures)
sys.exit(1 if failures else 0)
