#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 tutlouise
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Textures a game only draws into or samples are kept at half size with Metal's
lossy compression (build/dxmt-patches/0004-metal-lossy-textures.patch).

The patch is Objective-C against Metal, so this checks its text: it touches
winemetal's MTLDevice_newTexture only, keeps to Apple's documented limits
(Apple8+ GPU, private storage, no shader writes) and to the stricter ones it adds
(no views in another format, no atomics, no render target with mipmaps, an
allowlist of color formats), makes a refused texture again without it, can be
turned off, and is in the catalog. With the dxmt submodule checked out it also
applies every dxmt patch in order on the pinned dxmt.
"""
from pathlib import Path
import re, shutil, subprocess, sys, tempfile

root = Path(__file__).resolve().parents[2]
patches = root / 'build/dxmt-patches'
patch = (patches / '0004-metal-lossy-textures.patch').read_text(encoding='utf-8')
catalog = (root / 'app/Madeira/ConfigCatalog.generated.swift').read_text(encoding='utf-8')
gen = (root / 'build/tools/gen-config-catalog.py').read_text(encoding='utf-8')
failures = 0


def check(condition, label):
    global failures
    print(('PASS: ' if condition else 'FAIL: ') + label)
    if not condition:
        failures += 1


files = sorted(l.split(' b/')[-1] for l in patch.splitlines() if l.startswith('diff --git'))
check(files == ['src/winemetal/unix/winemetal_unix.c'], 'touches winemetal_unix.c only')
check(not [l for l in patch.splitlines() if l.startswith('-') and not l.startswith('---')], 'removes nothing')
added = '\n'.join(l[1:] for l in patch.splitlines() if l.startswith('+') and not l.startswith('+++'))
apply_fn = added[added.index('madeira_lossy_apply(id<MTLDevice> device'):]
apply_fn = apply_fn[:apply_fn.index('\n}\n')]
check('getenv("MADEIRA_METAL_LOSSY")' in added and '!strcmp(e, "0")' in added, 'env.MADEIRA_METAL_LOSSY = 0 turns it off, on by default')
check('supportsFamily:MTLGPUFamilyApple8' in added, 'only on Apple8+ GPUs')
check('desc.storageMode != MTLStorageModePrivate' in apply_fn, 'private storage only')
check(all(u in apply_fn for u in ('MTLTextureUsageShaderWrite', 'MTLTextureUsagePixelFormatView', '0x20')),
      'never with shader writes, views in another format or atomics')
check('(desc.usage & MTLTextureUsageRenderTarget) && desc.mipmapLevelCount > 1' in apply_fn,
      'never a render target that may get its mipmaps generated')
formats = set(re.findall(r'case (MTLPixelFormat\w+):', apply_fn))
check(formats == {'MTLPixelFormatRGBA8Unorm', 'MTLPixelFormatRGBA8Unorm_sRGB', 'MTLPixelFormatBGRA8Unorm',
                  'MTLPixelFormatBGRA8Unorm_sRGB', 'MTLPixelFormatRGBA16Float'},
      'formats: 8-bit unorm color and RGBA16Float only (no integer, 32-bit, depth, packed or block formats)')
types = set(re.findall(r'case (MTLTextureType\w+):', apply_fn))
check(types == {'MTLTextureType2D', 'MTLTextureType2DArray', 'MTLTextureType2DMultisample', 'MTLTextureTypeCube',
                'MTLTextureType3D'}, 'texture types: 2D, 2D array, multisample, cube and 3D only')
check('if (lossy_saved && !ret)' in added and 'MTLTextureCompressionTypeLossless' in added
      and 'atomic_store_explicit(&madeira_lossy_state, 0' in added,
      'a texture refused lossy is made again without it, and lossy stays off')
check(added.count('heapTextureSizeAndAlignWithDescriptor:desc') == 2, 'the saving is Metal\'s own size, with and without')
check('ConfigOption(key: "env.MADEIRA_METAL_LOSSY"' in catalog and '"env.MADEIRA_METAL_LOSSY": {' in gen,
      'catalog lists env.MADEIRA_METAL_LOSSY')

dxmt = root / 'dxmt'
if not (dxmt / 'src/winemetal/unix/winemetal_unix.c').exists() or not shutil.which('git'):
    print('SKIP: dxmt submodule not checked out, patch not applied')
else:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / 'dxmt'
        subprocess.run(['git', 'worktree', 'add', '--detach', '-q', str(work), 'HEAD'], cwd=dxmt, check=True)
        try:
            ok = True
            for p in sorted(patches.glob('*.patch')):
                r = subprocess.run(['git', 'apply', str(p)], cwd=work, capture_output=True, text=True)
                if r.returncode != 0:
                    print(r.stderr)
                    ok = False
                    break
            check(ok, 'every dxmt patch applies in order on the pinned dxmt')
            if ok:
                source = (work / 'src/winemetal/unix/winemetal_unix.c').read_text(encoding='utf-8')
                body = source[source.index('_MTLDevice_newTexture(void *obj) {'):]
                body = body[:body.index('\n}\n')]
                check(body.index('madeira_lossy_apply(device, desc') < body.index('[device newTextureWithDescriptor:desc]')
                      and body.index('if (wmtr_enabled())') < body.index('madeira_lossy_apply('),
                      'set after the descriptor is filled, before the texture is made, never in remote mode')
        finally:
            subprocess.run(['git', 'worktree', 'remove', '--force', str(work)], cwd=dxmt, capture_output=True)

print('PASS' if failures == 0 else 'FAILED (%d)' % failures)
sys.exit(1 if failures else 0)
