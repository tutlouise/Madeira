#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 tutlouise
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Large sample-only Direct3D 11 textures are made without their top level
while memory is tight (build/dxmt-patches/0005-d3d11-mip-drop.patch).

An 8 GB iPhone stops the app at about 6.1 GB and Deep Rock Galactic reached
4.4 GB in a mission. The patched CreateDeviceTextureInternal gives such a
texture mip bias 1 (half the width and height, one level fewer) on the
machinery mipClampBC built, while GetDesc keeps the game's descriptor.

Checks the patch's text, that every dxmt patch applies in order on the pinned
dxmt and that the patched sources call the shared rules, then compiles two
programs with ASan/UBSan and runs them:
- the pure rules of src/dxmt/dxmt_mip_drop.hpp: the settings, which formats
  and descriptors qualify, the SRV range rule (the same as before for every
  view), the copy rule over CopyResource between dropped and kept textures,
  the headroom cache (one reading per 200 ms, none once unavailable), the
  sampling guard, and Unreal Engine 4's streaming copies modelled level by
  level for decoded BC, native BC (the GPU samples it, as the A18 does) and
  8-bit color: no copy reads or writes a level that does not exist, no
  sampled level is ever left empty, whichever of the two textures dropped,
  and no refill runs without a decoded image (native BC is never decoded);
- MipDropBias out of the patched d3d11_texture_device.cpp against fakes:
  auto, 1 and 0, MADEIRA_D3D11_MIP_DROP_MB, the headroom read once per
  200 ms and never for an ineligible texture, nothing dropped without a
  reading, native BC dropped and counted in blocks, the [mip-drop] lines and
  their rate limit.
CHECK_MIP_DROP_SOURCE names a patched dxmt tree to check without the
submodule.
"""
from pathlib import Path
import os, re, shutil, subprocess, sys, tempfile

root = Path(__file__).resolve().parents[2]
patches = root / 'build/dxmt-patches'
patch = (patches / '0005-d3d11-mip-drop.patch').read_text(encoding='utf-8')
catalog = (root / 'app/Madeira/ConfigCatalog.generated.swift').read_text(encoding='utf-8')
gen = (root / 'build/tools/gen-config-catalog.py').read_text(encoding='utf-8')
readme = (patches / 'README.md').read_text(encoding='utf-8')
failures = 0


def check(condition, label):
    global failures
    print(('PASS: ' if condition else 'FAIL: ') + label)
    if not condition:
        failures += 1


FILES = ['src/d3d11/d3d11_context_impl.cpp', 'src/d3d11/d3d11_texture_device.cpp', 'src/dxmt/dxmt_context.cpp',
         'src/dxmt/dxmt_mip_drop.hpp', 'src/dxmt/dxmt_texture.hpp']
files = sorted(l.split(' b/')[-1] for l in patch.splitlines() if l.startswith('diff --git'))
check(files == FILES, 'touches the d3d11 texture device and contexts, the SRV binding and one new header only')
added = '\n'.join(l[1:] for l in patch.splitlines() if l.startswith('+') and not l.startswith('+++'))
check('env::getEnvVar("MADEIRA_D3D11_MIP_DROP")' in added and 'env::getEnvVar("MADEIRA_D3D11_MIP_DROP_MB")' in added,
      'reads env.MADEIRA_D3D11_MIP_DROP and env.MADEIRA_D3D11_MIP_DROP_MB')
check('static const MipDropConfig cfg = [] {' in added, 'the settings are read once')
for key in ('env.MADEIRA_D3D11_MIP_DROP', 'env.MADEIRA_D3D11_MIP_DROP_MB'):
    check('ConfigOption(key: "%s"' % key in catalog and '"%s": {' % key in gen, 'catalog lists ' + key)
check('`0005-d3d11-mip-drop.patch`' in readme and 'check-d3d11-mip-drop.py' in readme, 'README lists 0005')

POLICY_HARNESS = r'''
#include "dxmt_mip_drop.hpp"
#include <cstdio>
#include <string>
#include <vector>
using namespace dxmt::mip_drop;

static void say(bool ok, const char *label) { std::printf("%s %s\n", ok ? "ok" : "bad", label); }

static Texture2DFacts base() {
  Texture2DFacts t = {};
  t.width = 2048; t.height = 2048; t.mip_levels = 12; t.array_size = 1; t.sample_count = 1;
  t.format = 71; t.usage = 0; t.bind_flags = 0x8; t.cpu_access = 0; t.misc_flags = 0;
  return t;
}

/* The ml675 SRV rule exactly as it stood before 0005, for comparison. */
static ViewRange old_rule(uint32_t most, uint32_t count, uint32_t mips, uint32_t bias) {
  uint32_t phys = mips > bias ? mips - bias : 1;
  uint32_t m = most > bias ? most - bias : 0, c = count;
  if (count != (uint32_t)-1) {
    uint32_t drop = most < bias ? bias - most : 0;
    c = count > drop ? count - drop : 1;
  }
  bool clamped = false;
  if (m >= phys) { m = phys - 1; c = 1; clamped = true; }
  return {m, c, clamped};
}

/* Level-by-level model of what d3d11_context_impl.cpp does with the rules:
 * CopyTexture (PlanCopy + the lost marks), UpdateTexture (the ml1253 refill of
 * the physical top from the dropped level, gated on drop_kind (any BC) and
 * !supportsBCTextureCompression; the ml1252 refill of a lost level from the
 * one uploaded above it, gated on bc_decoded, which only a BC upload on a GPU
 * without BC has) and the SRV binding (FirstSampledLevel). Three kinds:
 * DECODED = BC where the GPU cannot sample it, NATIVE = BC blocks as they
 * are (A18), PLAIN = 8-bit color. A refill of a texture with no decoded
 * image would be a CPU decode or a null bc_decoded: g_bad_refill. */
enum { EMPTY = 0, FILLED = 1 };
enum Kind { DECODED, NATIVE, PLAIN };
static const char *const kKindName[] = {"decoded BC", "native BC", "8-bit"};
static bool g_oob = false, g_bad_refill = false;
struct Tex {
  uint32_t mips, bias;
  Kind kind;
  std::vector<int> lvl;
  uint32_t lost;
  uint32_t phys() const { return PhysicalMips(mips, bias); }
  bool bc() const { return kind != PLAIN; }
  bool gpu_bc() const { return kind == NATIVE; }
};
static Tex make(uint32_t mips, uint32_t bias, Kind kind, uint32_t init_mips) {
  Tex t{mips, bias, kind, {}, 0};
  t.lvl.assign(t.phys(), EMPTY);
  for (uint32_t m = bias; m < init_mips && m < mips; m++)   /* initial data for mips [0, init_mips) */
    t.lvl[m - bias] = FILLED;
  return t;
}
static void copy(const Tex &s, uint32_t sm, Tex &d, uint32_t dm) {
  const CopyPlan p = PlanCopy(sm, s.bias, dm, d.bias);
  if (!p.copy) {
    if (p.dst_lost) {
      if (p.dst_level >= d.phys()) g_oob = true; else d.lost |= 1u << p.dst_level;
    }
    return;
  }
  if (p.src_level >= s.phys() || p.dst_level >= d.phys()) { g_oob = true; return; }
  d.lvl[p.dst_level] = s.lvl[p.src_level];
  if ((s.lost >> p.src_level) & 1u) d.lost |= 1u << p.dst_level; else d.lost &= ~(1u << p.dst_level);
}
static void refill_from(Tex &d, uint32_t level) {
  if (d.kind != DECODED) g_bad_refill = true;
  while (level < d.phys() && ((d.lost >> level) & 1u)) { d.lvl[level] = FILLED; d.lost &= ~(1u << level); level++; }
}
static void upload(Tex &d, uint32_t m) {
  const bool drop_kind = d.bc();
  if (m < d.bias) {
    if (m + 1 == d.bias && (d.lost & 1u) && drop_kind && !d.gpu_bc()) refill_from(d, 0);
    return;
  }
  const bool bc_decoded = d.bc() && !d.gpu_bc();   /* the streamed-upload decode's own gate */
  const uint32_t p = m - d.bias;
  d.lvl[p] = FILLED;
  d.lost &= ~(1u << p);
  if (bc_decoded && ((d.lost >> (p + 1)) & 1u)) refill_from(d, p + 1);
}
/* The game's mip that LOD 0 shows, or -1 when a sampled level is empty (black). */
static int visible(const Tex &t) {
  const uint32_t start = FirstSampledLevel(t.lost, 0, t.phys());
  for (uint32_t l = start; l < t.phys(); l++)
    if (t.lvl[l] != FILLED || ((t.lost >> l) & 1u)) return -1;
  return int(start + t.bias);
}

struct Stream { const char *kind; uint32_t k, old_bias, new_bias; int decoded, other; };

int main() {
  say(ParseMode(nullptr) == Mode::Auto && ParseMode("") == Mode::Auto && ParseMode("auto") == Mode::Auto &&
      ParseMode("AUTO") == Mode::Auto && ParseMode("2") == Mode::Auto, "mode: unset, empty, auto or anything else is auto");
  say(ParseMode("0") == Mode::Off && ParseMode("off") == Mode::Off && ParseMode("No") == Mode::Off &&
      ParseMode("false") == Mode::Off, "mode: 0/off/no/false is off");
  say(ParseMode("1") == Mode::Always && ParseMode("Always") == Mode::Always, "mode: 1/always is always");
  say(ParseThresholdMB(nullptr) == 1536 && ParseThresholdMB("") == 1536 && ParseThresholdMB("2048") == 2048 &&
      ParseThresholdMB("0") == 0 && ParseThresholdMB("-5") == 1536 && ParseThresholdMB("12x") == 1536 &&
      ParseThresholdMB("99999999") == 1536, "MB: default 1536, a whole number 0-1048576, else the default");

  bool fmt = true;
  for (uint32_t f : {71u, 72u, 74u, 75u, 77u, 78u, 98u, 99u}) fmt &= ClassifyFormat(f).kind == Format::Bc && ClassifyFormat(f).texel_bytes == 4;
  fmt &= ClassifyFormat(80).texel_bytes == 1 && !ClassifyFormat(80).is_signed && ClassifyFormat(81).is_signed;
  fmt &= ClassifyFormat(83).texel_bytes == 2 && ClassifyFormat(84).is_signed && ClassifyFormat(84).kind == Format::Bc;
  for (uint32_t f : {28u, 29u, 87u, 91u}) fmt &= ClassifyFormat(f).kind == Format::Plain && ClassifyFormat(f).texel_bytes == 4;
  fmt &= ClassifyFormat(31).is_signed && ClassifyFormat(49).texel_bytes == 2 && ClassifyFormat(51).is_signed &&
         ClassifyFormat(61).texel_bytes == 1 && ClassifyFormat(63).is_signed;
  say(fmt, "formats: BC1/2/3/4/5/7 (decoded sizes) and 8-bit unorm/snorm color qualify");
  bool none = true;
  /* typeless BC and color, BC6H, integer, float, packed, B8G8R8X8, depth, A8, video */
  for (uint32_t f : {70u, 73u, 76u, 79u, 82u, 94u, 95u, 96u, 97u, 27u, 30u, 32u, 48u, 50u, 60u, 62u, 2u, 10u, 24u, 26u,
                     54u, 41u, 88u, 90u, 92u, 93u, 40u, 45u, 65u, 85u, 86u, 103u, 0u})
    none &= ClassifyFormat(f).kind == Format::None;
  say(none, "formats: typeless, BC6H, integer, float, packed, depth, B8G8R8X8, A8 and video formats stay whole");

  Texture2DFacts t = base();
  bool el = Eligible(t);
  for (uint32_t f : {72u, 74u, 77u, 78u, 80u, 81u, 83u, 84u, 98u, 99u, 28u, 87u, 61u}) { t = base(); t.format = f; el &= Eligible(t); }
  t = base(); t.usage = 1; el &= Eligible(t);
  t = base(); t.width = 1024; t.height = 1024; t.mip_levels = 2; el &= Eligible(t);
  t = base(); t.width = 4096; t.height = 1024; el &= Eligible(t);
  t = base(); t.width = 1032; el &= Eligible(t);   /* 516 is still whole 4x4 blocks */
  say(el, "eligible: a 1024x1024+ DEFAULT/IMMUTABLE BC or 8-bit texture bound as SRV only, with 2+ levels, "
          "whether or not the GPU samples BC");
  bool inel = true;
  const auto no = [&](Texture2DFacts x) { inel &= !Eligible(x); };
  t = base(); t.usage = 2; no(t);
  t = base(); t.usage = 3; no(t);
  for (uint32_t b : {0x0u, 0x28u, 0x48u, 0x88u, 0x208u, 0x20u}) { t = base(); t.bind_flags = b; no(t); }
  t = base(); t.cpu_access = 0x10000; no(t);
  for (uint32_t m : {0x1u, 0x2u, 0x4u, 0x80u, 0x100u, 0x200u, 0x800u, 0x1000u, 0x8000u, 0x20000u, 0x40000u, 0x80000u}) {
    t = base(); t.misc_flags = m; no(t);
  }
  t = base(); t.sample_count = 4; no(t);
  t = base(); t.array_size = 6; no(t);
  t = base(); t.array_size = 2; no(t);
  t = base(); t.mip_levels = 1; no(t);
  t = base(); t.width = 1023; no(t);
  t = base(); t.height = 1000; no(t);
  t = base(); t.width = 1028; no(t);   /* BC: a 514-wide top would not be whole blocks */
  t = base(); t.height = 1028; t.format = 98; no(t);
  t = base(); t.format = 95; no(t);
  say(inel, "not eligible: dynamic/staging, any other binding, CPU access, any misc flag (mips, shared, cube, clamp, "
            "GDI, tiled, protected), MSAA, arrays, one level, under 1024, half-block BC, BC6H");
  t = base(); t.format = 28; t.width = 1028;
  say(Eligible(t), "eligible: an 8-bit texture needs no block alignment");

  say(DroppedBytes(ClassifyFormat(71), 2048, 2048, false) == 16ull << 20 && DroppedBytes(ClassifyFormat(80), 2048, 2048, false) == 4ull << 20 &&
      DroppedBytes(ClassifyFormat(83), 2048, 2048, false) == 8ull << 20 && DroppedBytes(ClassifyFormat(61), 4096, 4096, false) == 16ull << 20,
      "saved bytes: the top level as Metal holds it (BC decoded: 4, 2 or 1 bytes a texel)");
  say(DroppedBytes(ClassifyFormat(71), 2048, 2048, true) == 2ull << 20 && DroppedBytes(ClassifyFormat(77), 2048, 2048, true) == 4ull << 20 &&
      DroppedBytes(ClassifyFormat(80), 2048, 2048, true) == 2ull << 20 && DroppedBytes(ClassifyFormat(84), 2048, 2048, true) == 4ull << 20 &&
      DroppedBytes(ClassifyFormat(99), 4096, 2048, true) == 8ull << 20 && DroppedBytes(ClassifyFormat(28), 2048, 2048, true) == 16ull << 20,
      "saved bytes: native BC counts its blocks (8 bytes BC1/BC4, 16 the others); 8-bit is the same either way");

  bool same = true, spec = true;
  for (uint32_t mips = 1; mips <= 15; mips++)
    for (uint32_t bias = 0; bias <= 3; bias++)
      for (uint32_t most = 0; most < mips + 2; most++)
        for (uint32_t count = 0; count <= mips + 1; count++)
          for (uint32_t c : {count, ~0u}) {
            const ViewRange a = PhysicalViewRange(most, c, mips, bias), b = bias ? old_rule(most, c, mips, bias) : ViewRange{most, c, false};
            same &= a.most == b.most && a.count == b.count && a.clamped == b.clamped;
            if (bias == 1 && mips >= 2 && c != ~0u && c >= 1 && most + c <= mips) {
              const uint32_t phys = PhysicalMips(mips, 1);
              spec &= !a.clamped && a.most + a.count <= phys;
              if (most + c > 1)   /* the levels it had that still exist, shifted down by one */
                spec &= a.most == (most ? most - 1 : 0) && a.count == most + c - (most ? most : 1);
              else                /* a view of only the dropped mip 0: the new level 0 */
                spec &= a.most == 0 && a.count == 1;
            }
          }
  say(same, "SRV range: the same as the rule before 0005 for every view and bias");
  say(spec, "SRV range: MostDetailedMip 0 is level 0, MipLevels loses the dropped level, a mip-0 view is the new level 0");
  ViewRange r = PhysicalViewRange(0, ~0u, 12, 1);
  say(r.most == 0 && r.count == ~0u && PhysicalViewRange(0, 12, 12, 1).count == 11 && PhysicalViewRange(3, 2, 12, 0).most == 3,
      "SRV range: 'all the rest' stays so, no bias is no change");

  bool bounds = true, both = true;
  for (uint32_t mips = 2; mips <= 14; mips++)
    for (uint32_t sb = 0; sb <= 2 && sb < mips; sb++)
      for (uint32_t db = 0; db <= 2 && db < mips; db++) {
        uint32_t copies = 0;
        for (uint32_t m = 0; m < mips; m++) {   /* CopyResource: every subresource to the same index */
          const CopyPlan p = PlanCopy(m, sb, m, db);
          if (p.copy) {
            copies++;
            bounds &= p.src_level < PhysicalMips(mips, sb) && p.dst_level < PhysicalMips(mips, db) &&
                      p.src_level + sb == m && p.dst_level + db == m;
          } else {
            bounds &= m < (sb > db ? sb : db) && p.dst_lost == (m >= db) && (!p.dst_lost || p.dst_level == m - db);
          }
        }
        both &= copies == mips - (sb > db ? sb : db);
        for (uint32_t sm = 0; sm < mips; sm++)   /* any CopySubresourceRegion between them */
          for (uint32_t dm = 0; dm < mips + 2; dm++) {
            const CopyPlan p = PlanCopy(sm, sb, dm, db);
            if (p.copy) bounds &= p.src_level < PhysicalMips(mips, sb) && p.dst_level + db == dm;
            else bounds &= sm < sb || dm < db;
          }
      }
  say(bounds, "copies: never read or write a level a texture does not have");
  say(both, "CopyResource between a dropped and a kept texture of one description copies every level both have");

  bool guard = true, compat = true;
  for (uint32_t lost = 0; lost < 256; lost++)
    for (uint32_t base = 0; base < 8; base++)
      for (uint32_t end = base + 1; end <= 8; end++) {
        uint32_t want = base;   /* the first level with no lost level from it down to the view's last but one */
        for (uint32_t l = base; l + 1 < end; l++) if ((lost >> l) & 1u) want = l + 1;
        guard &= FirstSampledLevel(lost, base, end) == want;
        uint32_t run = 0;
        while (base + run < 8 && ((lost >> (base + run)) & 1u)) run++;
        if ((lost & ~(((1u << run) - 1) << base) & ((1u << end) - 1) & ~((1u << base) - 1)) == 0) {
          uint32_t lvl = base;   /* ml1252's loop, for a lost run at the top only */
          while (lvl < 31 && ((lost >> lvl) & 1u) && (lvl + 1) < end) lvl++;
          compat &= FirstSampledLevel(lost, base, end) == lvl;
        }
      }
  say(guard, "sampling steps past the deepest lost level that has a level below it");
  say(compat, "sampling: a lost run at the top is stepped past exactly as ml1252 did");

  HeadroomCache cache;
  int queries = 0;
  int64_t reading = 1000;
  auto q = [&] { queries++; return reading; };
  bool cached = cache.get(0, q) == 1000 && queries == 1;
  for (uint64_t ms = 1; ms < 200; ms += 7) cached &= cache.get(ms, q) == 1000;
  cached &= queries == 1;
  reading = 3000;
  cached &= cache.get(150, q) == 1000 && queries == 1 && cache.get(200, q) == 3000 && queries == 2 &&
            cache.get(120, q) == 3000 && queries == 2;
  say(cached, "headroom: read once, then at most every 200 ms");
  HeadroomCache gone;
  queries = 0;
  reading = kHeadroomUnavailable;
  bool never = gone.get(5, q) == kHeadroomUnavailable && gone.get(100000, q) == kHeadroomUnavailable && queries == 1;
  say(never, "headroom: never asked again once unavailable");
  say(Drops(Mode::Auto, 1000, 1536) && !Drops(Mode::Auto, 1536, 1536) && !Drops(Mode::Auto, 4000, 1536) &&
      !Drops(Mode::Auto, kHeadroomUnknown, 1536) && !Drops(Mode::Auto, kHeadroomUnavailable, 1536) &&
      !Drops(Mode::Auto, 0, 0) && Drops(Mode::Always, kHeadroomUnavailable, 0) && !Drops(Mode::Off, 10, 1536),
      "auto drops only below the threshold with a reading; 1 always; 0 never");
  uint32_t logged = 0;
  for (uint64_t n = 1; n <= 100; n++) logged += ShouldLog(n);
  say(logged == 8 && ShouldLog(1) && ShouldLog(4) && !ShouldLog(5) && ShouldLog(64) && !ShouldLog(0),
      "log lines: the first four, then powers of two");

  /* Unreal Engine 4's texture streaming (D3D11 RHI), old texture 10 mips:
   * realloc = RHIAsyncReallocateTexture2D (no data, CopySubresourceRegion of
   * the shared mips old i -> new i+k, then the new top mips by Lock/Unlock =
   * UpdateSubresource, top first or last); create = RHIAsyncCreateTexture2D
   * (the new top mips as initial data, zeros below) + RHICopySharedMips;
   * shrink = streaming out (old i+k -> new i). Expected: the mip LOD 0 shows
   * where BC is decoded (refills), and for native BC and 8-bit color (no
   * refill: the same). The ideal is the new texture's own top (its bias); a
   * larger number is a texture that stays at the resolution the dropped old
   * one had until it streams again. */
  const Stream cases[] = {
    {"realloc", 1, 0, 0, 0, 0}, {"realloc", 1, 0, 1, 1, 1}, {"realloc", 1, 1, 1, 1, 2}, {"realloc", 1, 1, 0, 0, 2},
    {"realloc", 2, 0, 0, 0, 0}, {"realloc", 2, 0, 1, 1, 1}, {"realloc", 2, 1, 1, 1, 3}, {"realloc", 2, 1, 0, 0, 3},
    {"realloc-up", 2, 1, 1, 1, 3}, {"realloc-up", 2, 1, 0, 0, 3},
    {"create", 1, 0, 0, 0, 0}, {"create", 1, 0, 1, 1, 1}, {"create", 1, 1, 1, 2, 2}, {"create", 1, 1, 0, 2, 2},
    {"create", 2, 0, 1, 1, 1}, {"create", 2, 1, 1, 3, 3}, {"create", 2, 1, 0, 3, 3},
    {"shrink", 1, 0, 0, 0, 0}, {"shrink", 1, 1, 1, 1, 1}, {"shrink", 1, 1, 0, 0, 0}, {"shrink", 1, 0, 1, 1, 1},
    {"shrink", 2, 1, 1, 1, 1}, {"shrink", 2, 1, 0, 0, 0},
  };
  for (const Kind kind : {DECODED, NATIVE, PLAIN}) {
    bool streams = true, black = false;
    g_oob = g_bad_refill = false;
    for (const Stream &c : cases) {
      const uint32_t M = 10;
      const std::string how = c.kind;
      Tex old_t = make(M, c.old_bias, kind, M);
      int got;
      if (how == "shrink") {
        Tex n = make(M - c.k, c.new_bias, kind, 0);
        for (uint32_t i = 0; i + c.k < M; i++) copy(old_t, i + c.k, n, i);
        got = visible(n);
      } else {
        Tex n = make(M + c.k, c.new_bias, kind, how == "create" ? c.k : 0);
        for (uint32_t i = 0; i < M; i++) copy(old_t, i, n, i + c.k);
        if (how == "realloc") for (uint32_t m = 0; m < c.k; m++) upload(n, m);
        if (how == "realloc-up") for (uint32_t m = c.k; m-- > 0;) upload(n, m);
        got = visible(n);
      }
      const int want = kind == DECODED ? c.decoded : c.other;
      black |= got < 0;
      if (got != want) {
        std::printf("note %s k=%u old bias %u new bias %u %s: mip %d, expected %d\n", c.kind, c.k, c.old_bias, c.new_bias,
                    kKindName[kind], got, want);
        streams = false;
      }
    }
    bool resource = true;
    for (uint32_t sb = 0; sb <= 1; sb++)
      for (uint32_t db = 0; db <= 1; db++) {
        Tex s = make(10, sb, kind, 10), d = make(10, db, kind, 0);
        for (uint32_t m = 0; m < 10; m++) copy(s, m, d, m);
        resource &= visible(d) == int(sb > db ? sb : db);
      }
    const std::string k = kKindName[kind];
    say(!g_oob, ("UE4 streaming, " + k + ": no copy reads or writes a level that does not exist").c_str());
    say(!black, ("UE4 streaming, " + k + ": no sampled level is ever left empty, whichever texture dropped").c_str());
    say(streams, ("UE4 streaming, " + k + ": each grow/shrink shows the expected mip").c_str());
    say(!g_bad_refill, ("UE4 streaming, " + k + ": a refill only ever runs with a decoded image").c_str());
    say(resource, ("CopyResource, " + k + ": a kept copy of a dropped texture samples from its mip 1, never black").c_str());
  }
  return 0;
}
'''

DEVICE_HARNESS = r'''
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <sstream>
#include <string>
#include <thread>
#include <vector>
#include "d3d11_mip_clamp_policy.hpp"
#include "dxmt_mip_drop.hpp"
typedef uint32_t DXGI_FORMAT;
enum D3D11_USAGE { D3D11_USAGE_DEFAULT = 0, D3D11_USAGE_IMMUTABLE = 1, D3D11_USAGE_DYNAMIC = 2, D3D11_USAGE_STAGING = 3 };
enum D3D11_TEXTURE_LAYOUT { D3D11_TEXTURE_LAYOUT_UNDEFINED = 0, D3D11_TEXTURE_LAYOUT_ROW_MAJOR = 1 };
struct DXGI_SAMPLE_DESC { unsigned Count, Quality; };
struct D3D11_TEXTURE2D_DESC1 {
  unsigned Width, Height, MipLevels, ArraySize;
  DXGI_FORMAT Format;
  DXGI_SAMPLE_DESC SampleDesc;
  D3D11_USAGE Usage;
  unsigned BindFlags, CPUAccessFlags, MiscFlags;
  D3D11_TEXTURE_LAYOUT TextureLayout;
};
static int queries = 0;
static const char *g_headroom = nullptr;
static bool g_gpu_bc = false;
static std::vector<std::string> lines;
namespace dxmt {
namespace env {
std::string getEnvVar(const char *name) { const char *v = std::getenv(name); return v ? v : ""; }
}
namespace str {
template <typename... A> std::string format(A &&...a) { std::ostringstream o; (o << ... << a); return o.str(); }
}
struct Logger { static void err(const std::string &s) { lines.push_back(s); } };
#define ERR(...) Logger::err(str::format(__VA_ARGS__))
struct FakeMTLDevice { bool supportsBCTextureCompression() const { return g_gpu_bc; } };
struct MTLD3D11Device { FakeMTLDevice GetMTLDevice() { return {}; } };
static int64_t QueryHeadroomMB(int64_t *footprint_mb) {
  queries++;
  *footprint_mb = 4000;
  return g_headroom ? (int64_t)std::atoll(g_headroom) : mip_clamp::kHeadroomUnavailable;
}
@BLOCK@
}  // namespace dxmt
int main(int argc, char **argv) {
  dxmt::MTLD3D11Device dev;
  for (int i = 1; i < argc; i++) {
    const std::string a = argv[i];
    if (a.rfind("sleep=", 0) == 0) { std::this_thread::sleep_for(std::chrono::milliseconds(std::atoi(a.c_str() + 6))); continue; }
    if (a == "headroom=none") { g_headroom = nullptr; continue; }
    if (a.rfind("headroom=", 0) == 0) { g_headroom = argv[i] + 9; continue; }
    if (a == "gpu-bc") { g_gpu_bc = true; continue; }
    unsigned v[11] = {2048, 2048, 12, 71, 0, 8, 0, 0, 1, 1, 0};
    if (std::sscanf(a.c_str(), "%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5], &v[6],
                    &v[7], &v[8], &v[9], &v[10]) < 1)
      continue;
    D3D11_TEXTURE2D_DESC1 d = {};
    d.Width = v[0]; d.Height = v[1]; d.MipLevels = v[2]; d.Format = v[3]; d.Usage = (D3D11_USAGE)v[4];
    d.BindFlags = v[5]; d.CPUAccessFlags = v[6]; d.MiscFlags = v[7]; d.ArraySize = v[8]; d.SampleDesc.Count = v[9];
    d.TextureLayout = (D3D11_TEXTURE_LAYOUT)v[10];
    std::printf("bias=%u\n", dxmt::MipDropBias(&dev, d));
  }
  std::printf("queries=%d\n", queries);
  for (auto &l : lines) std::printf("log=%s\n", l.c_str());
  return 0;
}
'''

#            W,   H,   mips, format, usage, bind, cpu, misc, array, samples, layout
BC = '2048,2048,12,71,0,8,0,0,1,1,0'
INELIGIBLE = ['2048,2048,12,71,0,40,0,0,1,1,0',    # SRV + render target
              '2048,2048,12,71,0,8,0,4,6,1,0',     # cube
              '2048,2048,12,71,0,8,0,0,2,1,0',     # array
              '1023,2048,12,71,0,8,0,0,1,1,0',     # under 1024
              '2048,2048,1,71,0,8,0,0,1,1,0',      # one level
              '2048,2048,12,71,2,8,65536,0,1,1,0', # dynamic
              '2048,2048,12,71,3,0,131072,0,1,1,0',# staging
              '2048,2048,12,70,0,8,0,0,1,1,0',     # typeless
              '2048,2048,12,54,0,8,0,0,1,1,0',     # R16_FLOAT
              '2048,2048,12,71,0,8,0,1,1,1,0',     # GENERATE_MIPS
              '2048,2048,12,71,0,8,0,2,1,1,0',     # SHARED
              '2048,2048,12,71,0,8,0,0,1,4,0',     # MSAA
              '2048,2048,12,71,0,8,0,0,1,1,1']     # row-major layout


def harness_run(binary, args, **env):
    full = {k: v for k, v in os.environ.items() if not k.startswith('MADEIRA_D3D11_MIP_DROP')}
    full.update(env)
    out = subprocess.run([str(binary), *args], capture_output=True, text=True, env=full)
    if out.returncode != 0:
        print(out.stdout + out.stderr)
        return None
    res = {'bias': [], 'log': [], 'queries': -1}
    for l in out.stdout.splitlines():
        k, _, v = l.partition('=')
        if k == 'bias':
            res['bias'].append(int(v))
        elif k == 'log':
            res['log'].append(v)
        elif k == 'queries':
            res['queries'] = int(v)
    return res


def device_scenarios(binary, name):
    drops = lambda r: [l for l in r['log'] if 'textures created without their top level' in l]
    r = harness_run(binary, ['headroom=1000', BC, BC, BC])
    check(r is not None and r['bias'] == [1, 1, 1] and r['queries'] == 1 and
          any(l.startswith('[mip-drop] auto: ') and 'under 1536 MB' in l for l in r['log']) and
          drops(r) == ['[mip-drop] %d textures created without their top level: %d MB saved (auto: headroom 1000 MB '
                       '< 1536 MB); this one 2048x2048, DXGI format 71' % (n, 16 * n) for n in (1, 2, 3)],
          name + ': auto (unset) drops under 1536 MB of headroom, one reading for three textures, the [mip-drop] lines')
    r = harness_run(binary, ['headroom=3000', BC, BC], MADEIRA_D3D11_MIP_DROP='auto')
    check(r is not None and r['bias'] == [0, 0] and r['queries'] == 1 and not drops(r),
          name + ': auto keeps the top with 3000 MB of headroom')
    r = harness_run(binary, ['headroom=1000', BC, BC], MADEIRA_D3D11_MIP_DROP='0')
    check(r is not None and r['bias'] == [0, 0] and r['queries'] == 0 and
          any(l.startswith('[mip-drop] off') for l in r['log']) and not drops(r),
          name + ': 0 never drops and never asks for the headroom')
    r = harness_run(binary, [BC, '2048,2048,12,28,1,8,0,0,1,1,0', '4096,4096,13,61,0,8,0,0,1,1,0'], MADEIRA_D3D11_MIP_DROP='1')
    check(r is not None and r['bias'] == [1, 1, 1] and r['queries'] == 0 and
          drops(r)[-1] == '[mip-drop] 3 textures created without their top level: 48 MB saved (MADEIRA_D3D11_MIP_DROP = 1); '
                          'this one 4096x4096, DXGI format 61',
          name + ': 1 drops BC and 8-bit textures without a reading')
    r = harness_run(binary, ['headroom=3000', BC], MADEIRA_D3D11_MIP_DROP_MB='4096')
    check(r is not None and r['bias'] == [1] and 'headroom 3000 MB < 4096 MB' in ''.join(drops(r)),
          name + ': MADEIRA_D3D11_MIP_DROP_MB sets the threshold')
    r = harness_run(binary, ['headroom=none', BC, BC, BC])
    check(r is not None and r['bias'] == [0, 0, 0] and r['queries'] == 1 and
          sum('headroom is unavailable' in l for l in r['log']) == 1,
          name + ': no reading (remote Metal, an older winemetal) drops nothing, asks once and says so once')
    r = harness_run(binary, ['headroom=3000', BC, 'headroom=1000', BC, BC, 'sleep=250', BC, BC])
    check(r is not None and r['bias'] == [0, 0, 0, 1, 1] and r['queries'] == 2,
          name + ': the reading is reused for 200 ms, then read again')
    r = harness_run(binary, ['headroom=1000', *INELIGIBLE])
    check(r is not None and r['bias'] == [0] * len(INELIGIBLE) and r['queries'] == 0,
          name + ': ineligible textures keep every level and never ask for the headroom')
    r = harness_run(binary, ['gpu-bc', 'headroom=1000', BC, '2048,2048,12,98,0,8,0,0,1,1,0', '2048,1028,12,77,0,8,0,0,1,1,0',
                             '2048,2048,12,28,0,8,0,0,1,1,0'])
    check(r is not None and r['bias'] == [1, 1, 0, 1] and r['queries'] == 1 and
          drops(r)[-1] == '[mip-drop] 3 textures created without their top level: 22 MB saved (auto: headroom 1000 MB '
                          '< 1536 MB); this one 2048x2048, DXGI format 28',
          name + ': on a GPU that samples BC (A18), BC drops too and counts its blocks (BC1 2 MB, BC7 4 MB); '
                 'a half-block BC top stays whole')
    r = harness_run(binary, [BC] * 100, MADEIRA_D3D11_MIP_DROP='1')
    check(r is not None and len(drops(r)) == 8 and '100 textures' not in ''.join(drops(r)) and
          drops(r)[-1].startswith('[mip-drop] 64 textures created without their top level: 1024 MB saved'),
          name + ': [mip-drop] lines for the first four, then powers of two')


def build(folder, stem, text, includes):
    src = folder / (stem + '.cpp')
    src.write_text(text)
    cxx = shutil.which('c++') or shutil.which('clang++') or shutil.which('g++')
    flags = ['-std=c++20', '-O1', '-g', '-Wall', '-Wextra', '-Werror', '-Wno-unused-function']
    if sys.platform != 'win32':
        flags += ['-fsanitize=address,undefined', '-fno-sanitize-recover=all', '-pthread']
    out = subprocess.run([cxx, *flags, *('-I' + str(i) for i in includes), str(src), '-o', str(folder / stem)],
                         capture_output=True, text=True)
    if out.returncode != 0:
        print(out.stdout + out.stderr)
        return None
    return folder / stem


def device_block(source):
    start = source.index('/* ---- Madeira (build/dxmt-patches/0005-d3d11-mip-drop.patch): texture memory saver ----')
    end = source.index('/* ---- end of 0005\'s texture memory saver ---- */', start)
    return DEVICE_HARNESS.replace('@BLOCK@', source[start:end])


def check_tree(tree, tmp, name):
    texture = (tree / 'src/d3d11/d3d11_texture_device.cpp').read_text(encoding='utf-8')
    context = (tree / 'src/d3d11/d3d11_context_impl.cpp').read_text(encoding='utf-8')
    binding = (tree / 'src/dxmt/dxmt_context.cpp').read_text(encoding='utf-8')
    call = texture.index('mip_bias = MipClampAutoBias(finalDesc.Width')
    drop = texture.index('    if (!mip_bias)\n      mip_bias = MipDropBias(pDevice, finalDesc);\n', call)
    check(drop < texture.index('physDesc.Width     = std::max(1u, finalDesc.Width  >> mip_bias);', drop),
          name + ': CreateDeviceTextureInternal asks after both clamps and before the Metal texture is sized')
    check('mip_drop::PhysicalViewRange(' in texture and
          len(re.findall(r'if \(mip_bias_\)[^\n]*\n(?:\s*/?\*[^\n]*\n)*?\s*return E_INVALIDARG;', texture)) == 3,
          name + ': SRVs use PhysicalViewRange; RTV, DSV and UAV are refused for a texture missing levels')
    check('mip_drop::PlanCopy(cmd.Src.MipLevel, src_bias, cmd.Dst.MipLevel, dst_bias)' in context and
          'if (src_bias || dst_bias || src_lost || dst_lost) {' in context and
          'mip_drop::PlanCopy(0, 0, dst_level, t->mipBias())' in context,
          name + ': CopyTexture (CopyResource, CopySubresourceRegion, deferred contexts) and ResolveSubresource use PlanCopy')
    check('if (bc_decoded && refill_full_level &&' in context and 'if (mip_bias && bc_decoded' not in context and
          'if (mip_bias || dst->lostLevels()) {' in context,
          name + ': UpdateSubresource fills and refills lost levels whatever the bias')
    # Native BC (the GPU samples it) has no decoded image: every CPU decode and
    # every refill must be gated off for it, so a refill never runs on raw blocks.
    r1 = re.search(r'if \(cmd\.Dst\.MipLevel \+ 1 == mip_bias && \(dst->lostLevels\(\) & 1u\) && drop_kind &&'
                   r'[^{]*!device->GetMTLDevice\(\)\.supportsBCTextureCompression\(\)\) \{', context)
    decode = re.search(r'if \(bc_kind && cmd\.DstSize\.depth == 1 &&\s*!device->GetMTLDevice\(\)\.supportsBCTextureCompression\(\)',
                       context)
    staging = re.search(r'if \(\(cmd\.SrcFormat\.Flag & MTL_DXGI_FORMAT_BC\) &&\s*'
                        r'!device->GetMTLDevice\(\)\.supportsBCTextureCompression\(\)\) \{', context)
    callers = re.findall(r'\b(RefillLostLevels|UploadRefillLevel)\(', context)
    check(r1 is not None and decode is not None and staging is not None and context.count('bc_decoded.reset(') == 1 and
          callers.count('RefillLostLevels') == 3 and callers.count('UploadRefillLevel') == 3,
          name + ': native BC never reaches a decode or a refill (the dropped-top refill and the streamed decode '
                 'both need !supportsBCTextureCompression, the lower refill needs bc_decoded)')
    check('mip_drop::FirstSampledLevel(lost, view_base, view_end)' in binding,
          name + ': the SRV binding steps past lost levels with FirstSampledLevel')
    includes = [tree / 'src/dxmt', tree / 'src/d3d11']
    policy = build(tmp, 'policy', POLICY_HARNESS, includes)
    check(policy is not None, name + ': dxmt_mip_drop.hpp compiles on the host')
    if policy:
        out = subprocess.run([str(policy)], capture_output=True, text=True)
        if out.returncode != 0:
            print(out.stdout + out.stderr)
        check(out.returncode == 0, name + ': the policy program ran clean under ASan/UBSan')
        for l in out.stdout.splitlines():
            if l.startswith('note '):
                print(l)
            elif l.startswith(('ok ', 'bad ')):
                check(l.startswith('ok '), name + ': ' + l.split(' ', 1)[1])
    device = build(tmp, 'device', device_block(texture), includes)
    check(device is not None, name + ': MipDropBias compiles against the fakes')
    if device:
        device_scenarios(device, name)


source_override = os.environ.get('CHECK_MIP_DROP_SOURCE')   # a patched dxmt tree, without the submodule
dxmt = root / 'dxmt'
if source_override:
    with tempfile.TemporaryDirectory() as tmp:
        check_tree(Path(source_override), Path(tmp), 'given tree')
elif not (dxmt / 'src/d3d11/d3d11_texture_device.cpp').exists() or not shutil.which('git'):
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
                check_tree(work, Path(tmp), 'patched dxmt')
        finally:
            subprocess.run(['git', 'worktree', 'remove', '--force', str(work)], cwd=dxmt, capture_output=True)

print('PASS' if failures == 0 else 'FAILED (%d)' % failures)
sys.exit(1 if failures else 0)
