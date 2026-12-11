#ifndef CX4_H
#define CX4_H

// The Cx4 (Hitachi HG51B169) co-processor of Mega Man X2 and X3: ported from ares (ISC licence, see cx4.c)

#include <stdint.h>
#include <stdbool.h>

typedef struct Cx4 Cx4;

#include "snes.h"
#include "statehandler.h"

struct Cx4 {
  Snes* snes;

  uint16_t programRAM[2][256]; // instruction cache
  uint32_t dataROM[1024];      // 24-bit words
  uint8_t dataRAM[3072];

  // registers
  uint16_t pb;     // program bank (15 bits)
  uint8_t pc;      // program counter
  bool n, z, c, v, i;
  uint32_t a;      // accumulator (24 bits)
  uint16_t p;      // page register (15 bits)
  uint64_t mul;    // multiplier result (48 bits)
  uint32_t mdr;    // bus memory data register
  uint32_t rom;    // data ROM data buffer
  uint32_t ram;    // data RAM data buffer
  uint32_t mar;    // bus memory address register
  uint32_t dpr;    // data RAM address pointer
  uint32_t gpr[16];
  uint32_t stack[8]; // 23 bits each

  // io
  bool lock;
  bool halt;
  bool irq;        // 0 = enable, 1 = disable
  bool romSelect;  // 0 = 2 ROMs, 1 = 1 ROM
  uint8_t vector[32];
  uint8_t waitRom;
  uint8_t waitRam;
  bool suspendEnable;
  uint8_t suspendDuration;
  bool cacheEnable;
  bool cachePage;
  bool cachePreload;
  bool cacheLock[2];
  uint32_t cacheAddress[2];
  uint32_t cacheBase;
  uint16_t cachePb;
  uint8_t cachePc;
  bool dmaEnable;
  uint32_t dmaSource;
  uint32_t dmaTarget;
  uint16_t dmaLength;
  bool busEnable;
  bool busReading;
  bool busWriting;
  uint8_t busPending;
  uint32_t busAddress;

  // the catch-up model: what ares runs as a thread runs here, behind the CPU, until it has caught up
  uint16_t preloadOffset;  // the word the preload of the cache (7f48) loads next
  uint16_t dmaOffset;      // the byte the DMA moves next
  bool irqLine;            // the Cx4's /IRQ to the CPU
  uint64_t lastCycles;     // the master cycle the Cx4 was last caught up to
  int64_t budget;          // what it has still to run, in Cx4 clocks times the master clock's frequency
};

Cx4* cx4_init(Snes* snes);
void cx4_free(Cx4* cx4);
void cx4_reset(Cx4* cx4);
void cx4_handleState(Cx4* cx4, StateHandler* sh);
void cx4_run(Cx4* cx4); // catches the Cx4 up to the SNES's master cycle
bool cx4_busy(Cx4* cx4);
// the CPU's side
uint8_t cx4_read(Cx4* cx4, uint8_t bank, uint16_t adr);
void cx4_write(Cx4* cx4, uint8_t bank, uint16_t adr, uint8_t val);

#endif
