/**
 *    Name:        port.h
 *    Description: what a game's port says about itself (its game.c), and the frontend's config
 *
 *    The frontend (port_main.c) is the same for every SNES game: it runs the game's readable C on the board of
 *    snes_machine.h, on a thread of its own, and shows its frames with SDL3: a window, sound, the keyboard and
 *    gamepads (SDL3's gamepad API: XInput on Windows). A game adds only a PortGame.
 */
#ifndef PORT_H
#define PORT_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "snes_machine.h"

typedef struct PortGame
{
	const char *title;          /* the window's title */
	const char *short_name;     /* files: <short_name>.ini, <short_name>.srm */
	const char *rom_name;       /* the ROM looked for when the config names none */
	const char *header_title;   /* the internal name in the ROM's header (21 bytes, spaces trimmed): the right ROM */
	size_t rom_size;            /* its size without a copier header */
} PortGame;

extern const PortGame port_game;   /* the game's port defines it */

typedef struct PortConfig
{
	char rom[1024];
	int scale;                  /* the window: 256x224 times scale */
	bool fullscreen;
	bool vsync;
	bool aspect_4_3;            /* the SNES's pixels as a TV shows them (8:7), else square */
	bool linear;                /* smooth scaling */
	bool sound;
	int frequency;
	int latency_frames;         /* the sound queued ahead, in frames */
	int keys[MACHINE_BUTTONS];  /* SDL scancodes */
	bool gamepad;
	bool positional;            /* SNES buttons by their place on the pad (B: south), else by their labels */
	int deadzone;               /* the left stick as the D-pad, past this */
	int quit_key, fullscreen_key;
} PortConfig;

void port_config_defaults(PortConfig *config);
bool port_config_load(PortConfig *config, const char *path);    /* false: no file (the defaults stay) */
bool port_config_save(const PortConfig *config, const char *path);

#endif
