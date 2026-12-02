#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 tutlouise
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""A Direct3D 11 game that spins on an event query sleeps instead
(build/dxmt-patches/0002-d3d11-event-query-park.patch).

Unreal Engine 4 waits for the GPU with `while (GetData(event) == S_FALSE) {}`;
Deep Rock Galactic polled its frame-sync event 85 000 to 93 000 times a frame,
its render thread at full speed and the iPhone heating into throttling. Once a
query has been polled kEventStallThreshold times in a row, the patched GetData
flushes and sleeps in short naps until the event is signaled, for at most a
fixed budget, and answers S_FALSE only if the GPU still isn't there.

Checks the patch's text, that every dxmt patch applies in order on the pinned
dxmt, and then compiles eventParkEnabled / eventParkNap / noteEventPark and
ParkUntilSignaled out of the patched source against fakes (the Windows branch
with a fake NtDelayExecution, and the native branch) and runs them:
- an event already signaled answers S_OK at once, after one flush;
- an event the GPU reaches mid-sleep answers S_OK soon after;
- an event the GPU never reaches answers S_FALSE after the budget, not later;
- every park is counted for the [gpu-perf] line;
- MADEIRA_D3D11_EVENT_PARK=0 turns it off.
"""
from pathlib import Path
import os, re, shutil, subprocess, sys, tempfile

root = Path(__file__).resolve().parents[2]
patches = root / 'build/dxmt-patches'
patch = (patches / '0002-d3d11-event-query-park.patch').read_text(encoding='utf-8')
catalog = (root / 'app/Madeira/ConfigCatalog.generated.swift').read_text(encoding='utf-8')
gen = (root / 'build/tools/gen-config-catalog.py').read_text(encoding='utf-8')
failures = 0


def check(condition, label):
    global failures
    print(('PASS: ' if condition else 'FAIL: ') + label)
    if not condition:
        failures += 1


files = sorted(l.split(' b/')[-1] for l in patch.splitlines() if l.startswith('diff --git'))
check(files == ['src/d3d11/d3d11_context_imm.cpp', 'src/dxmt/dxmt_command_queue.cpp', 'src/dxmt/dxmt_command_queue.hpp'],
      'touches the d3d11 immediate context and the command queue only')
added = '\n'.join(l[1:] for l in patch.splitlines() if l.startswith('+') and not l.startswith('+++'))
removed = [l[1:] for l in patch.splitlines() if l.startswith('-') and not l.startswith('---')]
check('env::getEnvVar("MADEIRA_D3D11_EVENT_PARK") != "0"' in added, 'MADEIRA_D3D11_EVENT_PARK=0 turns it off, on by default')
check(all('[gpu-perf]' in l or 'char line[' in l or 'ro);' in l or 'refill_overbudget' in l or 'over-budget' in l
          for l in removed), 'removes nothing but the [gpu-perf] line it extends')
check('ConfigOption(key: "env.MADEIRA_D3D11_EVENT_PARK"' in catalog and '"env.MADEIRA_D3D11_EVENT_PARK": {' in gen,
      'catalog lists env.MADEIRA_D3D11_EVENT_PARK')

HARNESS = r'''
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <iostream>
#include <string>
#include <thread>
#ifdef _WIN32
typedef long LONG; typedef long long LONGLONG; typedef unsigned char BOOLEAN; typedef void *HMODULE;
typedef union { LONGLONG QuadPart; } LARGE_INTEGER;
#define WINAPI
#define FALSE 0
static std::atomic<int> naps{0}, bad_naps{0};
static LONG fake_delay(BOOLEAN, const LARGE_INTEGER *t) {
  naps++;
  if (t->QuadPart != -1000) bad_naps++;
  std::this_thread::sleep_for(std::chrono::nanoseconds(-t->QuadPart * 100));
  return 0;
}
static HMODULE GetModuleHandleW(const wchar_t *) { return (HMODULE)1; }
static void *GetProcAddress(HMODULE, const char *name) {
  return std::string(name) == "NtDelayExecution" ? (void *)&fake_delay : nullptr;
}
static int SwitchToThread() { return 1; }
#endif
namespace dxmt {
namespace env { std::string getEnvVar(const char *n) { const char *v = std::getenv(n); return v ? v : ""; } }
template <typename... A> void ERR(A &&...a) { (std::cerr << ... << a) << "\n"; }
enum class EventState { Pending, Signaled, Stall, Invalid };
struct MTLD3D11EventQuery {
  uint64_t at;
  EventState CheckEventState(uint64_t v) { return at <= v ? EventState::Signaled : EventState::Stall; }
};
struct { std::atomic<uint64_t> event_parks{0}, event_park_ns{0}; } g_perf;
struct Queue { std::atomic<uint64_t> v{0}; uint64_t SignaledEventSeqId() { return v.load(); } };
@TOP@
struct Ctx {
  Queue &cmd_queue;
  int flushes = 0;
  void Flush() { flushes++; }
@METHOD@
};
}  // namespace dxmt
using namespace dxmt;
static long long since(std::chrono::steady_clock::time_point t0) {
  return std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::steady_clock::now() - t0).count();
}
int main() {
  if (std::getenv("MADEIRA_D3D11_EVENT_PARK")) { std::puts(eventParkEnabled() ? "on" : "off"); return 0; }
  int fails = 0;
  auto expect = [&](bool ok, const char *what) { if (!ok) { std::printf("%s\n", what); fails++; } };
  Queue q; Ctx c{q};
  expect(eventParkEnabled(), "off without MADEIRA_D3D11_EVENT_PARK");
  { MTLD3D11EventQuery e{1}; q.v = 1; auto t0 = std::chrono::steady_clock::now();
    bool ok = c.ParkUntilSignaled(&e);
    expect(ok && since(t0) < 1000 && c.flushes == 1, "a signaled event was not answered at once after one flush"); }
  { MTLD3D11EventQuery e{2};
    std::thread t([&] { std::this_thread::sleep_for(std::chrono::microseconds(700)); q.v = 2; });
    auto t0 = std::chrono::steady_clock::now(); bool ok = c.ParkUntilSignaled(&e); long long us = since(t0);
    t.join();
    expect(ok && us >= 650 && us < 1950, "an event signaled mid-sleep was not answered S_OK soon after"); }
  { MTLD3D11EventQuery e{99}; auto t0 = std::chrono::steady_clock::now(); bool ok = c.ParkUntilSignaled(&e);
    long long us = since(t0);
    expect(!ok && us >= 2000 && us < 6000, "an event never signaled was not answered S_FALSE after the budget"); }
  expect(g_perf.event_parks == 3 && g_perf.event_park_ns > 0, "parks were not counted for [gpu-perf]");
#ifdef _WIN32
  expect(naps > 0 && bad_naps == 0, "the Windows branch did not nap through NtDelayExecution, 100 us each");
#endif
  if (!fails) std::puts("ok");
  return fails ? 1 : 0;
}
'''


def compile_and_run(folder, name, text, defines):
    src = folder / (name + '.cpp')
    src.write_text(text)
    cxx = shutil.which('c++') or shutil.which('clang++') or shutil.which('g++')
    flags = ['-std=c++20', '-O1', '-g', '-Wall', '-Wextra', '-Werror', *defines]
    if sys.platform != 'win32':
        flags += ['-fsanitize=address,undefined', '-fno-sanitize-recover=all', '-pthread']
    build = subprocess.run([cxx, *flags, str(src), '-o', str(folder / name)], capture_output=True, text=True)
    if build.returncode != 0:
        print(build.stdout + build.stderr)
        return False, None
    run = subprocess.run([str(folder / name)], capture_output=True, text=True)
    if run.returncode != 0:
        print(run.stdout + run.stderr)
    off = subprocess.run([str(folder / name)], capture_output=True, text=True,
                         env={**os.environ, 'MADEIRA_D3D11_EVENT_PARK': '0'}).stdout.strip()
    return run.returncode == 0 and run.stdout.strip() == 'ok', off


dxmt = root / 'dxmt'
if not (dxmt / 'src/d3d11/d3d11_context_imm.cpp').exists() or not shutil.which('git'):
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
                source = (work / 'src/d3d11/d3d11_context_imm.cpp').read_text(encoding='utf-8')
                top = source[source.index('/* MADEIRA (build/dxmt-patches/0002'):source.index('struct ContextInternalState')]
                method = re.search(r'  /\* See eventParkEnabled\..*?\n  }\n', source, re.S).group(0)
                stall = re.search(r'case EventState::Stall:\n(.*?)break;', source, re.S).group(1)
                check('eventParkEnabled() && ParkUntilSignaled(' in stall and 'hr = S_OK;' in stall,
                      'GetData parks only a stalled event query and answers S_OK when it got there')
                text = HARNESS.replace('@TOP@', top).replace('@METHOD@', method)
                folder = Path(tmp)
                for name, defines in (('windows', ['-D_WIN32']), ('native', [])):
                    passed, off = compile_and_run(folder, name, text, defines)
                    check(passed, name + ' branch: sleeps until the event is signaled, never past the budget')
                    check(off == 'off', name + ' branch: MADEIRA_D3D11_EVENT_PARK=0 answers at once')
        finally:
            subprocess.run(['git', 'worktree', 'remove', '--force', str(work)], cwd=dxmt, capture_output=True)

print('PASS' if failures == 0 else 'FAILED (%d)' % failures)
sys.exit(1 if failures else 0)
