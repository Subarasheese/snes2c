/*
 * The Cx4 (Hitachi HG51B169) co-processor of Mega Man X2 and X3, for LakeSnes.
 *
 * Ported to C from ares (https://github.com/ares-emulator/ares, commit 99a40a4):
 * ares/component/processor/hg51b/ (the HG51B core) and ares/sfc/coprocessor/hitachidsp/ (its memory map and
 * I/O ports in the cartridge), with the board's mapping from mia/Database/Super Famicom Boards.bml
 * (HITACHI-LOROM). ares's licence:
 *
 *   ares
 *
 *   Copyright (c) 2004-2025 ares team, Near et al
 *
 *   Permission to use, copy, modify, and/or distribute this software for any
 *   purpose with or without fee is hereby granted, provided that the above
 *   copyright notice and this permission notice appear in all copies.
 *
 *   THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
 *   WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
 *   MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
 *   ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
 *   WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
 *   ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
 *   OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
 *
 * What differs from ares:
 * - Timing: ares runs the chip as a thread at 20 MHz that stays ahead of the CPU. LakeSnes catches its parts up
 *   instead: cx4_run runs the chip until it has caught up with the SNES's master cycle (called from
 *   snes_runCycles, so before every access the CPU or the DMA makes). Its clock is ares's: 20,000,000 Hz against
 *   the master clock (315/88 * 6 MHz NTSC, 21,281,370 Hz PAL), counted exactly in integers.
 *   The work that ares does in one go but that shows in the status port while it lasts (the cache's preload
 *   from 7f48, the DMA from 7f47, a timed suspend) is done here a word, a byte or a clock at a time, so that the
 *   CPU sees the chip busy for as long as ares has it busy.
 * - The data ROM: ares loads it from a dump (hg51bs169.data.rom). Here it is computed (cx4_makeDataRom): its six
 *   tables are 1/x, sqrt(x), sin, asin, tan and cos, truncated; the formulas give the first and last value of
 *   every table as documented (fullsnes, "CX4ROM"). A dump can be given instead with the environment variable
 *   SNES_CX4_DATA_ROM (3,072 bytes, 24-bit little-endian words, as ares reads it).
 * - The IRQ: ares has a separate /IRQ pin on the CPU; LakeSnes has one wanted flag, so the Cx4's line is ORed
 *   with the PPU's timer IRQ (snes.c).
 */

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cx4.h"
#include "cpu.h"

#define CX4_FREQUENCY 20000000

static void cx4_step(Cx4* cx4, uint32_t clocks);
static void cx4_halt(Cx4* cx4);
static void cx4_main(Cx4* cx4);
static bool cx4_cache(Cx4* cx4);
static uint8_t cx4_readBus(Cx4* cx4, uint32_t address);
static void cx4_writeBus(Cx4* cx4, uint32_t address, uint8_t data);
static uint8_t cx4_readIO(Cx4* cx4, uint16_t adr);
static void cx4_writeIO(Cx4* cx4, uint16_t adr, uint8_t val);

// ---- the data ROM ----

static uint32_t cx4_truncate(double v) {
  // + a millionth: tan(45') is 1 exactly but comes out just under it in doubles; no other entry is that close
  double t = floor(v + 1e-6);
  if(t < 0) return 0;
  if(t > 0xffffff) return 0xffffff; // Div(0) and Cos(0) overflow
  return (uint32_t) t;
}

static void cx4_makeDataRom(uint32_t* rom) {
  const double pi = 3.14159265358979323846;
  for(int i = 0; i < 256; i++) {
    rom[0x000 + i] = i == 0 ? 0xffffff : 0x800000 / i; // 800000h/N
    // 100000h*sqrt(N), exactly: the integer square root of N << 40
    uint64_t square = (uint64_t) i << 40;
    uint64_t root = (uint64_t) sqrt((double) square);
    while(root * root > square) root--;
    while((root + 1) * (root + 1) <= square) root++;
    rom[0x100 + i] = (uint32_t) root;
  }
  for(int i = 0; i < 128; i++) {
    double angle = i * pi / 256; // 0..89 degrees in 128 steps
    rom[0x200 + i] = cx4_truncate(16777216.0 * sin(angle));
    rom[0x280 + i] = cx4_truncate(8388608.0 * asin(i / 128.0) / (pi / 2)); // 800000h/90' * asin(N/128)
    rom[0x300 + i] = cx4_truncate(65536.0 * tan(angle));
    rom[0x380 + i] = cx4_truncate(16777216.0 * cos(angle));
  }
}

static void cx4_loadDataRom(uint32_t* rom) {
  cx4_makeDataRom(rom);
  const char* path = getenv("SNES_CX4_DATA_ROM");
  if(path == NULL || path[0] == 0) return;
  FILE* f = fopen(path, "rb");
  uint8_t data[3072];
  if(f == NULL || fread(data, 1, sizeof(data), f) != sizeof(data)) {
    fprintf(stderr, "Cx4: could not read 3072 bytes from SNES_CX4_DATA_ROM, using the computed data ROM\n");
    if(f != NULL) fclose(f);
    return;
  }
  fclose(f);
  int differ = 0;
  for(int n = 0; n < 1024; n++) {
    uint32_t word = data[n * 3] | data[n * 3 + 1] << 8 | data[n * 3 + 2] << 16;
    if(word != rom[n]) differ++;
    rom[n] = word;
  }
  fprintf(stderr, "Cx4: data ROM from SNES_CX4_DATA_ROM (%d of 1024 words differ from the computed one)\n", differ);
}

// ---- setup ----

Cx4* cx4_init(Snes* snes) {
  Cx4* cx4 = malloc(sizeof(Cx4));
  memset(cx4, 0, sizeof(Cx4));
  cx4->snes = snes;
  cx4_loadDataRom(cx4->dataROM);
  cx4_reset(cx4);
  return cx4;
}

void cx4_free(Cx4* cx4) {
  free(cx4);
}

void cx4_reset(Cx4* cx4) {
  // HG51B::power: r = {}, io = {} (with io's defaults); the caches, the data RAM and the stack stay
  cx4->pb = 0; cx4->pc = 0;
  cx4->n = cx4->z = cx4->c = cx4->v = cx4->i = false;
  cx4->a = 0; cx4->p = 0; cx4->mul = 0; cx4->mdr = 0; cx4->rom = 0; cx4->ram = 0; cx4->mar = 0; cx4->dpr = 0;
  memset(cx4->gpr, 0, sizeof(cx4->gpr));
  cx4->lock = false;
  cx4->halt = true;
  cx4->irq = false;
  cx4->romSelect = true;
  memset(cx4->vector, 0, sizeof(cx4->vector));
  cx4->waitRom = 3;
  cx4->waitRam = 3;
  cx4->suspendEnable = false;
  cx4->suspendDuration = 0;
  cx4->cacheEnable = false;
  cx4->cachePage = false;
  cx4->cachePreload = false;
  cx4->cacheLock[0] = cx4->cacheLock[1] = false;
  cx4->cacheAddress[0] = cx4->cacheAddress[1] = 0;
  cx4->cacheBase = 0;
  cx4->cachePb = 0;
  cx4->cachePc = 0;
  cx4->dmaEnable = false;
  cx4->dmaSource = 0;
  cx4->dmaTarget = 0;
  cx4->dmaLength = 0;
  cx4->busEnable = false;
  cx4->busReading = false;
  cx4->busWriting = false;
  cx4->busPending = 0;
  cx4->busAddress = 0;
  cx4->preloadOffset = 0;
  cx4->dmaOffset = 0;
  cx4->irqLine = false;
  cx4->lastCycles = 0; // snes_reset sets the master cycle to 0
  cx4->budget = 0;
}

void cx4_handleState(Cx4* cx4, StateHandler* sh) {
  sh_handleWordArray(sh, cx4->programRAM[0], 256);
  sh_handleWordArray(sh, cx4->programRAM[1], 256);
  sh_handleByteArray(sh, cx4->dataRAM, 3072);
  sh_handleBools(sh, &cx4->n, &cx4->z, &cx4->c, &cx4->v, &cx4->i, &cx4->lock, &cx4->halt, &cx4->irq,
    &cx4->romSelect, &cx4->suspendEnable, &cx4->cacheEnable, &cx4->cachePage, &cx4->cachePreload,
    &cx4->cacheLock[0], &cx4->cacheLock[1], &cx4->dmaEnable, &cx4->busEnable, &cx4->busReading,
    &cx4->busWriting, &cx4->irqLine, NULL);
  sh_handleBytes(sh, &cx4->pc, &cx4->waitRom, &cx4->waitRam, &cx4->suspendDuration, &cx4->cachePc,
    &cx4->busPending, NULL);
  sh_handleByteArray(sh, cx4->vector, 32);
  sh_handleWords(sh, &cx4->pb, &cx4->p, &cx4->cachePb, &cx4->dmaLength, &cx4->preloadOffset, &cx4->dmaOffset,
    NULL);
  sh_handleInts(sh, &cx4->a, &cx4->mdr, &cx4->rom, &cx4->ram, &cx4->mar, &cx4->dpr,
    &cx4->cacheAddress[0], &cx4->cacheAddress[1], &cx4->cacheBase, &cx4->dmaSource, &cx4->dmaTarget,
    &cx4->busAddress, NULL);
  for(int i = 0; i < 16; i++) sh_handleInts(sh, &cx4->gpr[i], NULL);
  for(int i = 0; i < 8; i++) sh_handleInts(sh, &cx4->stack[i], NULL);
  sh_handleLongLongs(sh, &cx4->mul, &cx4->lastCycles, (uint64_t*) &cx4->budget, NULL);
}

// ---- timing ----

static int64_t cx4_masterFrequency(Cx4* cx4) {
  // in units of the master cycle's credit below: NTSC 315/88*6 MHz (times 88), PAL 21,281,370 Hz
  return cx4->snes->palTiming ? 21281370 : 1890000000;
}

static int64_t cx4_credit(Cx4* cx4) {
  return cx4->snes->palTiming ? CX4_FREQUENCY : (int64_t) CX4_FREQUENCY * 88;
}

void cx4_run(Cx4* cx4) {
  uint64_t now = cx4->snes->cycles;
  if(now == cx4->lastCycles) return;
  cx4->budget += (int64_t) (now - cx4->lastCycles) * cx4_credit(cx4);
  cx4->lastCycles = now;
  int64_t cost = cx4_masterFrequency(cx4);
  while(cx4->budget > 0) {
    // waiting with nothing on the bus: ares steps one clock at a time, all of them at once here
    bool idle = cx4->lock || (cx4->suspendEnable && cx4->suspendDuration == 0) ||
      (!cx4->suspendEnable && !cx4->cacheEnable && !cx4->dmaEnable && cx4->halt);
    if(idle && !cx4->busEnable) {
      int64_t clocks = (cx4->budget + cost - 1) / cost;
      cx4->budget -= clocks * cost;
      break;
    }
    cx4_main(cx4);
  }
}

static void cx4_step(Cx4* cx4, uint32_t clocks) {
  // HG51B::step: the bus access started by the registers 2e and 2f
  if(cx4->busEnable) {
    if(cx4->busPending > clocks) {
      cx4->busPending -= clocks;
    } else {
      cx4->busEnable = false;
      cx4->busPending = 0;
      if(cx4->busReading) {
        cx4->busReading = false;
        cx4->mdr = cx4_readBus(cx4, cx4->busAddress);
      }
      if(cx4->busWriting) {
        cx4->busWriting = false;
        cx4_writeBus(cx4, cx4->busAddress, cx4->mdr);
      }
    }
  }
  // HitachiDSP::step: the time
  cx4->budget -= (int64_t) clocks * cx4_masterFrequency(cx4);
}

// ---- the chip's bus (HitachiDSP, Mapping 0: LoROM) ----

static bool cx4_addressROM(uint32_t address, uint32_t* linear) {
  // 00-3f,80-bf:8000-ffff; c0-ff:0000-ffff
  if((address & 0x408000) == 0x008000 || (address & 0xc00000) == 0xc00000) {
    *linear = (((address & 0x3f0000) >> 1) | (address & 0x7fff)) & 0x1fffff;
    return true;
  }
  return false;
}

static bool cx4_addressRAM(uint32_t address) {
  // 70-77:0000-7fff (the cartridge's save RAM: Mega Man X2 and X3 have none)
  return (address & 0xf88000) == 0x700000;
}

static bool cx4_addressDRAM(uint32_t address) {
  // 00-3f,80-bf:6000-6bff,7000-7bff
  return (address & 0x40e000) == 0x006000 && (address & 0x0c00) != 0x0c00;
}

static bool cx4_addressIO(uint32_t address) {
  // 00-3f,80-bf:6c00-6fff,7c00-7fff
  return (address & 0x40ec00) == 0x006c00;
}

static uint8_t cx4_readDRAM(Cx4* cx4, uint32_t address, uint8_t data) {
  address &= 0xfff;
  if(address >= 0xc00) return data;
  return cx4->dataRAM[address];
}

static void cx4_writeDRAM(Cx4* cx4, uint32_t address, uint8_t data) {
  address &= 0xfff;
  if(address >= 0xc00) return;
  cx4->dataRAM[address] = data;
}

static uint8_t cx4_romByte(Cx4* cx4, uint32_t linear) {
  // LakeSnes's ROM is grown to a power of two the way ares's bus.mirror folds addresses
  Cart* cart = cx4->snes->cart;
  return cart->rom[linear & (cart->romSize - 1)];
}

static uint8_t cx4_readBus(Cx4* cx4, uint32_t address) {
  uint32_t linear;
  address &= 0xffffff;
  if(cx4_addressROM(address, &linear)) return cx4_romByte(cx4, linear);
  if(cx4_addressRAM(address)) return 0x00; // no save RAM: 0, not open bus
  if(cx4_addressDRAM(address)) return cx4_readDRAM(cx4, address, 0);
  if(cx4_addressIO(address)) return cx4_readIO(cx4, address);
  return 0x00;
}

static void cx4_writeBus(Cx4* cx4, uint32_t address, uint8_t data) {
  uint32_t linear;
  address &= 0xffffff;
  if(cx4_addressROM(address, &linear)) return;
  if(cx4_addressRAM(address)) return;
  if(cx4_addressDRAM(address)) { cx4_writeDRAM(cx4, address, data); return; }
  if(cx4_addressIO(address)) { cx4_writeIO(cx4, address, data); return; }
}

static uint32_t cx4_wait(Cx4* cx4, uint32_t address) {
  uint32_t linear;
  address &= 0xffffff;
  if(cx4_addressROM(address, &linear)) return 1 + cx4->waitRom;
  if(cx4_addressRAM(address)) return 1 + cx4->waitRam;
  return 0;
}

// ---- HG51B ----

static void cx4_halt(Cx4* cx4) {
  // HitachiDSP::halt
  cx4->halt = true;
  if(cx4->irq == 0) {
    cx4->i = true;
    cx4->irqLine = true;
    cpu_setIrq(cx4->snes->cpu, true);
  }
}

static bool cx4_running(Cx4* cx4) {
  return cx4->cacheEnable || cx4->dmaEnable || cx4->busPending || !cx4->halt;
}

bool cx4_busy(Cx4* cx4) {
  return cx4->cacheEnable || cx4->dmaEnable || cx4->busPending;
}

static void cx4_loadWord(Cx4* cx4, int page, int offset, uint32_t address) {
  cx4_step(cx4, cx4_wait(cx4, address));
  uint8_t lo = cx4_readBus(cx4, address);
  cx4_step(cx4, cx4_wait(cx4, address + 1));
  uint8_t hi = cx4_readBus(cx4, address + 1);
  cx4->programRAM[page][offset] = lo | hi << 8;
}

// HG51B::cache: whether the page pb is in the cache, loading it if it can
static bool cx4_cache(Cx4* cx4) {
  uint32_t address = (cx4->cacheBase + cx4->pb * 512) & 0xffffff;
  if(cx4->cachePreload == 0) {
    // try to use the current page ...
    if(cx4->cacheAddress[cx4->cachePage] == address) return cx4->cacheEnable = false, true;
    // if it's not valid, try to use the other page ...
    cx4->cachePage ^= 1;
    if(cx4->cacheAddress[cx4->cachePage] == address) return cx4->cacheEnable = false, true;
    // if it's not valid, try to load into the other page ...
    if(cx4->cacheLock[cx4->cachePage]) cx4->cachePage ^= 1;
    // if it's locked, try to load into the first page ...
    if(cx4->cacheLock[cx4->cachePage]) return cx4->cacheEnable = false, false;
  }
  cx4->cachePreload = 0;
  cx4->cacheAddress[cx4->cachePage] = address;
  for(int offset = 0; offset < 256; offset++) {
    cx4_loadWord(cx4, cx4->cachePage, offset, address);
    address = (address + 2) & 0xffffff;
  }
  cx4->cacheEnable = false;
  return true;
}

// the cache's preload (7f48), a word at a time: ares's cache() when it runs from main()
static void cx4_preload(Cx4* cx4) {
  if(cx4->preloadOffset == 0) {
    if(cx4->cachePreload == 0) {
      // not a preload: what cache() does when it finds the page (or cannot load it)
      uint32_t address = (cx4->cacheBase + cx4->pb * 512) & 0xffffff;
      if(cx4->cacheAddress[cx4->cachePage] == address) { cx4->cacheEnable = false; return; }
      cx4->cachePage ^= 1;
      if(cx4->cacheAddress[cx4->cachePage] == address) { cx4->cacheEnable = false; return; }
      if(cx4->cacheLock[cx4->cachePage]) cx4->cachePage ^= 1;
      if(cx4->cacheLock[cx4->cachePage]) { cx4->cacheEnable = false; return; }
    }
    cx4->cachePreload = 0;
    cx4->cacheAddress[cx4->cachePage] = (cx4->cacheBase + cx4->pb * 512) & 0xffffff;
  }
  uint32_t address = (cx4->cacheAddress[cx4->cachePage] + cx4->preloadOffset * 2) & 0xffffff;
  cx4_loadWord(cx4, cx4->cachePage, cx4->preloadOffset, address);
  if(++cx4->preloadOffset == 256) {
    cx4->preloadOffset = 0;
    cx4->cacheEnable = false;
  }
}

// HG51B::dma, a byte at a time
static void cx4_dma(Cx4* cx4) {
  if(cx4->dmaOffset >= cx4->dmaLength) {
    cx4->dmaOffset = 0;
    cx4->dmaEnable = false;
    return;
  }
  uint32_t source = (cx4->dmaSource + cx4->dmaOffset) & 0xffffff;
  uint32_t target = (cx4->dmaTarget + cx4->dmaOffset) & 0xffffff;
  uint32_t linear;
  bool sourceROM = cx4_addressROM(source, &linear), targetROM = cx4_addressROM(target, &linear);
  if((sourceROM && targetROM) || (cx4_addressRAM(source) && cx4_addressRAM(target))) {
    cx4->lock = true; // (the DMA stays enabled: it starts again once 7f53 unlocks the chip)
    cx4->dmaOffset = 0;
    return;
  }
  cx4_step(cx4, cx4_wait(cx4, source));
  uint8_t data = cx4_readBus(cx4, source);
  cx4_step(cx4, cx4_wait(cx4, target));
  cx4_writeBus(cx4, target, data);
  if(++cx4->dmaOffset >= cx4->dmaLength) {
    cx4->dmaOffset = 0;
    cx4->dmaEnable = false;
  }
}

static void cx4_advance(Cx4* cx4) {
  if(++cx4->pc == 0) {
    if(cx4->cachePage == 1) { cx4_halt(cx4); return; }
    cx4->cachePage = 1;
    if(cx4->cacheLock[cx4->cachePage]) { cx4_halt(cx4); return; }
    cx4->pb = cx4->p;
    if(!cx4_cache(cx4)) { cx4_halt(cx4); return; }
  }
}

static void cx4_suspend(Cx4* cx4) {
  if(!cx4->suspendDuration) { cx4_step(cx4, 1); return; } // indefinite
  // ares steps the whole duration at once; a clock at a time here, so the CPU sees it suspended meanwhile
  cx4_step(cx4, 1);
  if(--cx4->suspendDuration == 0) cx4->suspendEnable = false;
}

static void cx4_execute(Cx4* cx4);

static void cx4_main(Cx4* cx4) {
  if(cx4->lock) { cx4_step(cx4, 1); return; }
  if(cx4->suspendEnable) { cx4_suspend(cx4); return; }
  if(cx4->cacheEnable) { cx4_preload(cx4); return; }
  if(cx4->dmaEnable) { cx4_dma(cx4); return; }
  if(cx4->halt) { cx4_step(cx4, 1); return; }
  cx4_execute(cx4);
}

// ---- registers (registers.cpp) ----

static uint32_t cx4_readRegister(Cx4* cx4, uint8_t address) {
  address &= 0x7f;
  switch(address) {
    case 0x01: return (cx4->mul >> 24) & 0xffffff;
    case 0x02: return cx4->mul & 0xffffff;
    case 0x03: return cx4->mdr;
    case 0x08: return cx4->rom;
    case 0x0c: return cx4->ram;
    case 0x13: return cx4->mar;
    case 0x1c: return cx4->dpr;
    case 0x20: return cx4->pc;
    case 0x28: return cx4->p;
    case 0x2e:
      cx4->busEnable = true;
      cx4->busReading = true;
      cx4->busPending = cx4->waitRom;
      cx4->busAddress = cx4->mar;
      return 0x000000;
    case 0x2f:
      cx4->busEnable = true;
      cx4->busReading = true;
      cx4->busPending = cx4->waitRam;
      cx4->busAddress = cx4->mar;
      return 0x000000;
    // constant registers
    case 0x50: return 0x000000;
    case 0x51: return 0xffffff;
    case 0x52: return 0x00ff00;
    case 0x53: return 0xff0000;
    case 0x54: return 0x00ffff;
    case 0x55: return 0xffff00;
    case 0x56: return 0x800000;
    case 0x57: return 0x7fffff;
    case 0x58: return 0x008000;
    case 0x59: return 0x007fff;
    case 0x5a: return 0xff7fff;
    case 0x5b: return 0xffff7f;
    case 0x5c: return 0x010000;
    case 0x5d: return 0xfeffff;
    case 0x5e: return 0x000100;
    case 0x5f: return 0x00feff;
  }
  // general purpose registers
  if(address >= 0x60) return cx4->gpr[address & 0xf];
  return 0x000000; // verified
}

static void cx4_writeRegister(Cx4* cx4, uint8_t address, uint32_t data) {
  address &= 0x7f;
  data &= 0xffffff;
  switch(address) {
    case 0x01: cx4->mul = (cx4->mul & 0xffffff) | ((uint64_t) data << 24); return;
    case 0x02: cx4->mul = (cx4->mul & 0xffffff000000ull) | data; return;
    case 0x03: cx4->mdr = data; return;
    case 0x08: cx4->rom = data; return;
    case 0x0c: cx4->ram = data; return;
    case 0x13: cx4->mar = data; return;
    case 0x1c: cx4->dpr = data; return;
    case 0x20: cx4->pc = data & 0xff; return;
    case 0x28: cx4->p = data & 0x7fff; return;
    case 0x2e:
      cx4->busEnable = true;
      cx4->busWriting = true;
      cx4->busPending = cx4->waitRom;
      cx4->busAddress = cx4->mar;
      return;
    case 0x2f:
      cx4->busEnable = true;
      cx4->busWriting = true;
      cx4->busPending = cx4->waitRam;
      cx4->busAddress = cx4->mar;
      return;
  }
  if(address >= 0x60) cx4->gpr[address & 0xf] = data;
}

// ---- instructions (instructions.cpp) ----

static void cx4_push(Cx4* cx4) {
  for(int i = 7; i > 0; i--) cx4->stack[i] = cx4->stack[i - 1];
  cx4->stack[0] = ((uint32_t) cx4->pb << 8 | cx4->pc) & 0x7fffff;
}

static void cx4_pull(Cx4* cx4) {
  uint32_t pc = cx4->stack[0];
  for(int i = 0; i < 7; i++) cx4->stack[i] = cx4->stack[i + 1];
  cx4->stack[7] = 0;
  cx4->pb = (pc >> 8) & 0x7fff;
  cx4->pc = pc & 0xff;
}

static uint32_t cx4_flagsNZ(Cx4* cx4, uint32_t x) {
  x &= 0xffffff;
  cx4->n = x & 0x800000;
  cx4->z = x == 0;
  return x;
}

static uint32_t cx4_add(Cx4* cx4, uint32_t x, uint32_t y) {
  x &= 0xffffff; y &= 0xffffff;
  int32_t z = (int32_t) (x + y);
  cx4->n = z & 0x800000;
  cx4->z = (z & 0xffffff) == 0;
  cx4->c = z > 0xffffff;
  cx4->v = ~(x ^ y) & (x ^ (uint32_t) z) & 0x800000;
  return z & 0xffffff;
}

static uint32_t cx4_sub(Cx4* cx4, uint32_t x, uint32_t y) {
  x &= 0xffffff; y &= 0xffffff;
  int32_t z = (int32_t) x - (int32_t) y;
  cx4->n = z & 0x800000;
  cx4->z = (z & 0xffffff) == 0;
  cx4->c = z >= 0;
  cx4->v = ~(x ^ y) & (x ^ (uint32_t) z) & 0x800000; // (as ares has it)
  return (uint32_t) z & 0xffffff;
}

static uint32_t cx4_signExtend24(uint32_t a) {
  return (a & 0x800000) ? (a | 0xff000000) : a;
}

static uint32_t cx4_asr(Cx4* cx4, uint32_t a, uint32_t s) {
  s &= 0x1f;
  if(s > 24) s = 0;
  a = (uint32_t) ((int32_t) cx4_signExtend24(a & 0xffffff) >> s);
  return cx4_flagsNZ(cx4, a);
}

static uint32_t cx4_ror(Cx4* cx4, uint32_t a, uint32_t s) {
  s &= 0x1f;
  if(s > 24) s = 0;
  a &= 0xffffff;
  a = (a >> s) | (a << (24 - s));
  return cx4_flagsNZ(cx4, a);
}

static uint32_t cx4_shl(Cx4* cx4, uint32_t a, uint32_t s) {
  s &= 0x1f;
  if(s > 24) s = 0;
  return cx4_flagsNZ(cx4, (a & 0xffffff) << s);
}

static uint32_t cx4_shr(Cx4* cx4, uint32_t a, uint32_t s) {
  s &= 0x1f;
  if(s > 24) s = 0;
  return cx4_flagsNZ(cx4, (a & 0xffffff) >> s);
}

static uint64_t cx4_mul(uint32_t x, uint32_t y) {
  int64_t product = (int64_t) (int32_t) cx4_signExtend24(x & 0xffffff) * (int32_t) cx4_signExtend24(y & 0xffffff);
  return (uint64_t) product & 0xffffffffffffull;
}

static uint32_t cx4_dataRamAddress(uint32_t address) {
  address &= 0xfff;
  if(address >= 0xc00) address -= 0x400;
  return address;
}

static void cx4_rdram(Cx4* cx4, int byte, uint32_t address) {
  address = cx4_dataRamAddress(address);
  cx4->ram = (cx4->ram & ~(0xffu << (byte * 8))) | ((uint32_t) cx4->dataRAM[address] << (byte * 8));
}

static void cx4_wrram(Cx4* cx4, int byte, uint32_t address) {
  address = cx4_dataRamAddress(address);
  cx4->dataRAM[address] = cx4->ram >> (byte * 8);
}

static void cx4_jump(Cx4* cx4, uint8_t data, bool far, bool take, bool call) {
  if(!take) return;
  if(call) cx4_push(cx4);
  if(far) cx4->pb = cx4->p;
  cx4->pc = data;
  cx4_step(cx4, 2);
}

// the decoder: ares's instruction table (instruction.cpp) as a switch on the top six bits
static void cx4_instruction(Cx4* cx4, uint16_t op) {
  static const uint8_t shifts[4] = {0, 1, 8, 16};
  const uint8_t reg = op & 0x7f;
  const uint8_t imm = op & 0xff;
  const uint8_t sub = (op >> 8) & 3;
  const uint8_t shift = shifts[sub];
  const bool far = (op >> 9) & 1;
  const uint32_t as = (cx4->a << shift) & 0xffffff;
  switch(op >> 10) {
    case 0x00: case 0x01: break; // NOP, ???
    case 0x02: cx4_jump(cx4, imm, far, true, false); break;   // JMP
    case 0x03: cx4_jump(cx4, imm, far, cx4->z, false); break; // JMP EQ
    case 0x04: cx4_jump(cx4, imm, far, cx4->c, false); break; // JMP GE
    case 0x05: cx4_jump(cx4, imm, far, cx4->n, false); break; // JMP MI
    case 0x06: cx4_jump(cx4, imm, far, cx4->v, false); break; // JMP VS
    case 0x07: // WAIT
      if(cx4->busEnable) cx4_step(cx4, cx4->busPending);
      break;
    case 0x08: break; // ???
    case 0x09: { // SKIP V, C, Z, N
      bool flag = sub == 0 ? cx4->v : sub == 1 ? cx4->c : sub == 2 ? cx4->z : cx4->n;
      if(flag == (bool) (op & 1)) {
        cx4_advance(cx4);
        cx4_step(cx4, 1);
      }
      break;
    }
    case 0x0a: cx4_jump(cx4, imm, far, true, true); break;   // JSR
    case 0x0b: cx4_jump(cx4, imm, far, cx4->z, true); break; // JSR EQ
    case 0x0c: cx4_jump(cx4, imm, far, cx4->c, true); break; // JSR GE
    case 0x0d: cx4_jump(cx4, imm, far, cx4->n, true); break; // JSR MI
    case 0x0e: cx4_jump(cx4, imm, far, cx4->v, true); break; // JSR VS
    case 0x0f: // RTS
      cx4_pull(cx4);
      cx4_step(cx4, 2);
      break;
    case 0x10: cx4->mar = (cx4->mar + 1) & 0xffffff; break; // INC MAR
    case 0x11: break; // ???
    case 0x12: cx4_sub(cx4, cx4_readRegister(cx4, reg), as); break; // CMPR A<<s,reg
    case 0x13: cx4_sub(cx4, imm, as); break;                         // CMPR A<<s,imm
    case 0x14: cx4_sub(cx4, as, cx4_readRegister(cx4, reg)); break;  // CMP A<<s,reg
    case 0x15: cx4_sub(cx4, as, imm); break;                         // CMP A<<s,imm
    case 0x16:
      if(sub == 1) cx4->a = cx4_flagsNZ(cx4, (uint32_t) (int32_t) (int8_t) cx4->a);   // SXB
      if(sub == 2) cx4->a = cx4_flagsNZ(cx4, (uint32_t) (int32_t) (int16_t) cx4->a);  // SXW
      break;
    case 0x17: break; // ???
    case 0x18: // LD A/MDR/MAR,reg; LD P,Rn
      if(sub == 0) cx4->a = cx4_readRegister(cx4, reg) & 0xffffff;
      if(sub == 1) cx4->mdr = cx4_readRegister(cx4, reg) & 0xffffff;
      if(sub == 2) cx4->mar = cx4_readRegister(cx4, reg) & 0xffffff;
      if(sub == 3) cx4->p = cx4->gpr[op & 0xf] & 0x7fff;
      break;
    case 0x19: // LD A/MDR/MAR/P,imm
      if(sub == 0) cx4->a = imm;
      if(sub == 1) cx4->mdr = imm;
      if(sub == 2) cx4->mar = imm;
      if(sub == 3) cx4->p = imm;
      break;
    case 0x1a: if(sub != 3) cx4_rdram(cx4, sub, cx4->a); break;             // RDRAM n,A
    case 0x1b: if(sub != 3) cx4_rdram(cx4, sub, cx4->dpr + imm); break;     // RDRAM n,imm
    case 0x1c: cx4->rom = cx4->dataROM[cx4->a & 0x3ff]; break;               // RDROM A
    case 0x1d: cx4->rom = cx4->dataROM[op & 0x3ff]; break;                   // RDROM imm
    case 0x1e: break; // ???
    case 0x1f:
      if(sub == 0) cx4->p = (cx4->p & 0x7f00) | imm;                         // LD PL,imm
      if(sub == 1) cx4->p = (cx4->p & 0x00ff) | (op & 0x7f) << 8;            // LD PH,imm
      break;
    case 0x20: cx4->a = cx4_add(cx4, as, cx4_readRegister(cx4, reg)); break; // ADD
    case 0x21: cx4->a = cx4_add(cx4, as, imm); break;
    case 0x22: cx4->a = cx4_sub(cx4, cx4_readRegister(cx4, reg), as); break; // SUBR
    case 0x23: cx4->a = cx4_sub(cx4, imm, as); break;
    case 0x24: cx4->a = cx4_sub(cx4, as, cx4_readRegister(cx4, reg)); break; // SUB
    case 0x25: cx4->a = cx4_sub(cx4, as, imm); break;
    case 0x26: cx4->mul = cx4_mul(cx4->a, cx4_readRegister(cx4, reg)); break; // MUL
    case 0x27: cx4->mul = cx4_mul(cx4->a, imm); break;
    case 0x28: cx4->a = cx4_flagsNZ(cx4, ~as ^ cx4_readRegister(cx4, reg)); break; // XNOR
    case 0x29: cx4->a = cx4_flagsNZ(cx4, ~as ^ imm); break;
    case 0x2a: cx4->a = cx4_flagsNZ(cx4, as ^ cx4_readRegister(cx4, reg)); break;  // XOR
    case 0x2b: cx4->a = cx4_flagsNZ(cx4, as ^ imm); break;
    case 0x2c: cx4->a = cx4_flagsNZ(cx4, as & cx4_readRegister(cx4, reg)); break;  // AND
    case 0x2d: cx4->a = cx4_flagsNZ(cx4, as & imm); break;
    case 0x2e: cx4->a = cx4_flagsNZ(cx4, as | cx4_readRegister(cx4, reg)); break;  // OR
    case 0x2f: cx4->a = cx4_flagsNZ(cx4, as | imm); break;
    case 0x30: cx4->a = cx4_shr(cx4, cx4->a, cx4_readRegister(cx4, reg)); break;   // SHR
    case 0x31: cx4->a = cx4_shr(cx4, cx4->a, op & 0x1f); break;
    case 0x32: cx4->a = cx4_asr(cx4, cx4->a, cx4_readRegister(cx4, reg)); break;   // ASR
    case 0x33: cx4->a = cx4_asr(cx4, cx4->a, op & 0x1f); break;
    case 0x34: cx4->a = cx4_ror(cx4, cx4->a, cx4_readRegister(cx4, reg)); break;   // ROR
    case 0x35: cx4->a = cx4_ror(cx4, cx4->a, op & 0x1f); break;
    case 0x36: cx4->a = cx4_shl(cx4, cx4->a, cx4_readRegister(cx4, reg)); break;   // SHL
    case 0x37: cx4->a = cx4_shl(cx4, cx4->a, op & 0x1f); break;
    case 0x38: // ST reg,A; ST reg,MDR
      if(sub == 0) cx4_writeRegister(cx4, reg, cx4->a);
      if(sub == 1) cx4_writeRegister(cx4, reg, cx4->mdr);
      break;
    case 0x39: break; // ???
    case 0x3a: if(sub != 3) cx4_wrram(cx4, sub, cx4->a); break;           // WRRAM n,A
    case 0x3b: if(sub != 3) cx4_wrram(cx4, sub, cx4->dpr + imm); break;   // WRRAM n,imm
    case 0x3c: { // SWAP A,Rn
      uint32_t t = cx4->a;
      cx4->a = cx4->gpr[op & 0xf];
      cx4->gpr[op & 0xf] = t;
      break;
    }
    case 0x3d: break; // ???
    case 0x3e: // CLEAR
      cx4->a = 0;
      cx4->p = 0;
      cx4->ram = 0;
      cx4->dpr = 0;
      break;
    case 0x3f: cx4_halt(cx4); break; // HALT
  }
}

static void cx4_execute(Cx4* cx4) {
  if(!cx4_cache(cx4)) { cx4_halt(cx4); return; }
  uint16_t opcode = cx4->programRAM[cx4->cachePage][cx4->pc];
  cx4_advance(cx4);
  cx4_step(cx4, 1);
  cx4_instruction(cx4, opcode);
}

// ---- the I/O ports (hitachidsp/memory.cpp) ----

static uint8_t cx4_readIO(Cx4* cx4, uint16_t adr) {
  uint16_t address = 0x7c00 | (adr & 0x03ff);
  switch(address) {
    case 0x7f40: return cx4->dmaSource;
    case 0x7f41: return cx4->dmaSource >> 8;
    case 0x7f42: return cx4->dmaSource >> 16;
    case 0x7f43: return cx4->dmaLength;
    case 0x7f44: return cx4->dmaLength >> 8;
    case 0x7f45: return cx4->dmaTarget;
    case 0x7f46: return cx4->dmaTarget >> 8;
    case 0x7f47: return cx4->dmaTarget >> 16;
    case 0x7f48: return cx4->cachePage;
    case 0x7f49: return cx4->cacheBase;
    case 0x7f4a: return cx4->cacheBase >> 8;
    case 0x7f4b: return cx4->cacheBase >> 16;
    case 0x7f4c: return cx4->cacheLock[0] << 0 | cx4->cacheLock[1] << 1;
    case 0x7f4d: return cx4->cachePb;
    case 0x7f4e: return cx4->cachePb >> 8;
    case 0x7f4f: return cx4->cachePc;
    case 0x7f50: return cx4->waitRam << 0 | cx4->waitRom << 4;
    case 0x7f51: return cx4->irq;
    case 0x7f52: return cx4->romSelect;
    case 0x7f53: case 0x7f54: case 0x7f55: case 0x7f56: case 0x7f57:
    case 0x7f59: case 0x7f5b: case 0x7f5c: case 0x7f5d: case 0x7f5e:
    case 0x7f5f:
      return cx4->suspendEnable << 0 | cx4->i << 1 | cx4_running(cx4) << 6 | cx4_busy(cx4) << 7;
  }
  // vectors
  if(address >= 0x7f60 && address <= 0x7f7f) return cx4->vector[address & 0x1f];
  // registers
  if((address >= 0x7f80 && address <= 0x7faf) || (address >= 0x7fc0 && address <= 0x7fef)) {
    address &= 0x3f;
    return cx4->gpr[address / 3] >> (address % 3 * 8);
  }
  return 0x00;
}

static void cx4_writeIO(Cx4* cx4, uint16_t adr, uint8_t data) {
  uint16_t address = 0x7c00 | (adr & 0x03ff);
  switch(address) {
    case 0x7f40: cx4->dmaSource = (cx4->dmaSource & 0xffff00) | data; return;
    case 0x7f41: cx4->dmaSource = (cx4->dmaSource & 0xff00ff) | data << 8; return;
    case 0x7f42: cx4->dmaSource = (cx4->dmaSource & 0x00ffff) | data << 16; return;
    case 0x7f43: cx4->dmaLength = (cx4->dmaLength & 0xff00) | data; return;
    case 0x7f44: cx4->dmaLength = (cx4->dmaLength & 0x00ff) | data << 8; return;
    case 0x7f45: cx4->dmaTarget = (cx4->dmaTarget & 0xffff00) | data; return;
    case 0x7f46: cx4->dmaTarget = (cx4->dmaTarget & 0xff00ff) | data << 8; return;
    case 0x7f47:
      cx4->dmaTarget = (cx4->dmaTarget & 0x00ffff) | data << 16;
      if(cx4->halt) {
        cx4->dmaEnable = true;
        cx4->dmaOffset = 0;
      }
      return;
    case 0x7f48:
      cx4->cachePage = data & 1;
      if(cx4->halt) {
        cx4->pb = cx4->cachePb;
        cx4->cachePreload = 1;
        cx4->cacheEnable = true;
        cx4->preloadOffset = 0;
      }
      return;
    case 0x7f49: cx4->cacheBase = (cx4->cacheBase & 0xffff00) | data; return;
    case 0x7f4a: cx4->cacheBase = (cx4->cacheBase & 0xff00ff) | data << 8; return;
    case 0x7f4b: cx4->cacheBase = (cx4->cacheBase & 0x00ffff) | data << 16; return;
    case 0x7f4c:
      cx4->cacheLock[0] = data & 1;
      cx4->cacheLock[1] = (data >> 1) & 1;
      return;
    case 0x7f4d: cx4->cachePb = (cx4->cachePb & 0x7f00) | data; return;
    case 0x7f4e: cx4->cachePb = (cx4->cachePb & 0x00ff) | (data << 8 & 0x7f00); return;
    case 0x7f4f:
      cx4->cachePc = data;
      if(cx4->halt) {
        cx4->halt = false;
        cx4->pb = cx4->cachePb;
        cx4->pc = cx4->cachePc;
      }
      return;
    case 0x7f50:
      cx4->waitRam = data & 7;
      cx4->waitRom = (data >> 4) & 7;
      return;
    case 0x7f51:
      cx4->irq = data & 1;
      if(cx4->irq == 1) {
        cx4->i = false;
        cx4->irqLine = false;
        cpu_setIrq(cx4->snes->cpu, cx4->snes->inIrq); // the line the PPU's timer may still hold
      }
      return;
    case 0x7f52: cx4->romSelect = data & 1; return;
    case 0x7f53:
      cx4->lock = false;
      cx4->halt = true;
      return;
    case 0x7f55: cx4->suspendEnable = true; cx4->suspendDuration = 0; return; // indefinite
    case 0x7f56: cx4->suspendEnable = true; cx4->suspendDuration = 32; return;
    case 0x7f57: cx4->suspendEnable = true; cx4->suspendDuration = 64; return;
    case 0x7f58: cx4->suspendEnable = true; cx4->suspendDuration = 96; return;
    case 0x7f59: cx4->suspendEnable = true; cx4->suspendDuration = 128; return;
    case 0x7f5a: cx4->suspendEnable = true; cx4->suspendDuration = 160; return;
    case 0x7f5b: cx4->suspendEnable = true; cx4->suspendDuration = 192; return;
    case 0x7f5c: cx4->suspendEnable = true; cx4->suspendDuration = 224; return;
    case 0x7f5d: cx4->suspendEnable = false; return; // resume
    case 0x7f5e: cx4->i = false; return; // does not deassert the CPU's IRQ line
  }
  // vectors
  if(address >= 0x7f60 && address <= 0x7f7f) {
    cx4->vector[address & 0x1f] = data;
    return;
  }
  // registers
  if((address >= 0x7f80 && address <= 0x7faf) || (address >= 0x7fc0 && address <= 0x7fef)) {
    address &= 0x3f;
    int shift = address % 3 * 8;
    cx4->gpr[address / 3] = (cx4->gpr[address / 3] & ~(0xffu << shift)) | (uint32_t) data << shift;
    return;
  }
}

// ---- the CPU's side: the HITACHI-LOROM board ----

uint8_t cx4_read(Cx4* cx4, uint8_t bank, uint16_t adr) {
  Snes* snes = cx4->snes;
  if((bank & 0x7f) < 0x40) {
    if(adr >= 0x8000) {
      // ROM, 00-3f,80-bf:8000-ffff
      if(!cx4_busy(cx4)) return cx4_romByte(cx4, ((bank & 0x3f) << 15) | (adr & 0x7fff));
      // the chip has the bus: the CPU's reads of 00:ffc0-ffff return the I/O ports (the vectors it overrides)
      if((bank & 0x7f) == 0 && adr >= 0xffc0) return cx4_readIO(cx4, 0x7f40 | (adr & 0x3f));
      return OPEN_BUS(snes);
    }
    if(adr >= 0x6000) {
      if((adr & 0x0c00) == 0x0c00) return cx4_readIO(cx4, adr); // 6c00-6fff, 7c00-7fff
      return cx4_readDRAM(cx4, adr, snes->openBus);               // 6000-6bff, 7000-7bff
    }
    return OPEN_BUS(snes);
  }
  if(bank >= 0x70 && bank <= 0x77 && adr < 0x8000) return 0x00; // save RAM: none, 0 (not open bus)
  return OPEN_BUS(snes);
}

void cx4_write(Cx4* cx4, uint8_t bank, uint16_t adr, uint8_t val) {
  if((bank & 0x7f) < 0x40 && adr >= 0x6000 && adr < 0x8000) {
    if((adr & 0x0c00) == 0x0c00) cx4_writeIO(cx4, adr, val);
    else cx4_writeDRAM(cx4, adr, val);
  }
}
