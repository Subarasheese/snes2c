/**
 *    Name:        port_main.c
 *    Description: the SNES port frontend: a game's readable C natively, with SDL3 (window, sound, keyboard,
 *                 gamepads) around the board of snes_machine.h
 *
 *    Usage: <game> [ROM] [--frames N] [--screenshot FRAME file.bmp] [--input script.txt] [--hashes file.txt
 *                  [--blank LOW HIGH]] [--record script.txt] [--fast]
 *    The ROM: the argument, else the config's rom, else PortGame.rom_name next to the program. --frames quits after
 *    N frames, --screenshot saves the picture after FRAME frames (checks without a person, e.g. with
 *    SDL_VIDEO_DRIVER=dummy SDL_AUDIO_DRIVER=dummy). --input replays player 1's pads from a script (snesref's:
 *    lines "FRAME BUTTONS", letters among B Y s S U D L R A X l r, '-' for none), --hashes writes snesref's hashes of
 *    each frame (snesref --hashes, --blank as there): the port itself checked against the reference, frame by frame.
 *    --record writes player 1's pads as they are played, in the same script form: a game played by a person replayed
 *    by the reference (or by --input).
 *    --fast runs without the pace (and without sound).
 *    The game runs on a thread of its own, from its reset (its C never returns). At the end of each frame
 *    (MachineHost.frame_done, on the game's stack) it hands the picture and the sound over and waits; the main
 *    thread shows them, takes the pads, and lets the next frame run. Quitting jumps out of the game's thread
 *    (longjmp to where it started: nothing of the C needs unwinding).
 *    The pace is the sound's (60.0988 frames a second, NTSC: the sound queue is kept 'latency_frames' deep), or a
 *    timer when sound is off. Files: <short_name>.ini (written with the defaults the first time) and
 *    <short_name>.srm (the cartridge's battery RAM) next to the program.
 */
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <SDL3/SDL.h>
#include <SDL3/SDL_main.h>

#include "port.h"

#define FRAME_NS 16639263ull    /* NTSC: 21477272 Hz / (262 * 1364 - 2) a frame on average, 60.0988 frames a second */
#define VISIBLE_TOP 16          /* LakeSnes's 512x480 picture: the 224 lines are rows 16 to 463 */
#define VISIBLE_HEIGHT 448
#define MAX_SAMPLES 2048

typedef struct Shared
{
	SDL_Semaphore *ready, *go;
	SDL_AtomicInt quit;
	uint8_t pixels[MACHINE_WIDTH * MACHINE_HEIGHT * 4];
	int16_t sound[MAX_SAMPLES * 2];
	int samples;                /* the next frame's sound, in stereo pairs */
	uint16_t buttons;
	bool hashing;
	long blank_low, blank_high;
	uint64_t hashes[6];         /* the frame's, when hashing */
	const char *stopped;        /* why the game stopped, or NULL */
	uint32_t stopped_at;
} Shared;

static Shared shared;
static jmp_buf game_exit;

static void frame_done(void *user)
{
	Shared *s = user;
	if (s->hashing)
		machine_hashes(s->hashes, s->blank_low, s->blank_high);
	machine_picture(s->pixels);
	machine_sound(s->sound, s->samples);
	SDL_SignalSemaphore(s->ready);
	SDL_WaitSemaphore(s->go);
	if (SDL_GetAtomicInt(&s->quit))
		longjmp(game_exit, 1);
	machine_set_buttons(1, s->buttons);
}

static void stopped(void *user, const char *why, uint32_t address)
{
	Shared *s = user;
	s->stopped = why;
	s->stopped_at = address;
	SDL_SetAtomicInt(&s->quit, 1);
	SDL_SignalSemaphore(s->ready);
	longjmp(game_exit, 1);
}

static int game_thread(void *user)
{
	(void)user;
	if (!setjmp(game_exit))
		machine_run_readable();
	return 0;
}

static uint8_t *read_file(const char *path, size_t *size)
{
	return SDL_LoadFile(path, size);
}

/* the ROM without a copier header, when it is the game's: NULL and a message otherwise */
static uint8_t *load_rom(const char *path, size_t *size, char *why, size_t why_size)
{
	uint8_t *data = read_file(path, size);
	if (!data)
	{
		SDL_snprintf(why, why_size, "Cannot read the ROM %s.\nPut your own dump of the game there, or name it in "
			"%s.ini ([General] rom = ...).", path, port_game.short_name);
		return NULL;
	}
	if (*size % 1024 == 512)
	{
		memmove(data, data + 512, *size - 512);     /* a copier's header */
		*size -= 512;
	}
	bool right = *size == port_game.rom_size;
	if (right && port_game.header_title)
	{
		/* the header of a LoROM ($7FC0) or a HiROM ($FFC0) game: the name, 21 bytes padded with spaces */
		right = false;
		for (size_t header = 0x7fc0; header <= 0xffc0 && header + 21 <= *size; header += 0x8000)
		{
			char name[22];
			memcpy(name, data + header, 21);
			name[21] = 0;
			for (int i = 20; i >= 0 && name[i] == ' '; i--)
				name[i] = 0;
			if (!strcmp(name, port_game.header_title))
				right = true;
		}
	}
	if (!right)
	{
		SDL_snprintf(why, why_size, "%s is not %s (%zu bytes, header \"%s\" expected).", path, port_game.title,
			port_game.rom_size, port_game.header_title ? port_game.header_title : "");
		SDL_free(data);
		return NULL;
	}
	return data;
}

typedef struct
{
	long frame;
	uint16_t buttons;
} Press;

/* snesref's input script: NULL if it cannot be read */
static Press *read_script(const char *path, int *count)
{
	FILE *file = fopen(path, "r");
	if (!file)
		return NULL;
	const char *letters = "BYsSUDLRAXlr";
	int capacity = 64;
	Press *presses = SDL_malloc(capacity * sizeof(Press));
	*count = 0;
	char line[256];
	while (fgets(line, sizeof(line), file))
	{
		char *hash = strchr(line, '#');
		if (hash)
			*hash = 0;
		long frame;
		char buttons[64];
		if (sscanf(line, "%ld %63s", &frame, buttons) != 2)
			continue;
		uint16_t mask = 0;
		for (const char *c = buttons; *c && *c != '-'; c++)
		{
			const char *at = strchr(letters, *c);
			if (at)
				mask |= 1 << (at - letters);
		}
		if (*count == capacity)
			presses = SDL_realloc(presses, (capacity *= 2) * sizeof(Press));
		presses[(*count)++] = (Press){ frame, mask };
	}
	fclose(file);
	return presses;
}

/* a script's line: from frame 'frame' on, 'buttons' held */
static void record_press(FILE *file, long frame, uint16_t buttons)
{
	const char *letters = "BYsSUDLRAXlr";
	fprintf(file, "%ld ", frame);
	if (!buttons)
		fputc('-', file);
	for (int bit = 0; letters[bit]; bit++)
		if (buttons & (1 << bit))
			fputc(letters[bit], file);
	fputc('\n', file);
	fflush(file);
}

/* what the script holds in frame 'frame' */
static uint16_t script_buttons(const Press *presses, int count, long frame)
{
	uint16_t held = 0;
	for (int i = 0; i < count && presses[i].frame <= frame; i++)
		held = presses[i].buttons;
	return held;
}

static void file_beside(char *path, size_t size, const char *base, const char *name, const char *extension)
{
	SDL_snprintf(path, size, "%s%s%s", base ? base : "", name, extension);
}

/* SNES buttons from the keyboard and every gamepad open */
static uint16_t read_pads(const PortConfig *config, SDL_Gamepad **pads, int pad_count)
{
	uint16_t buttons = 0;
	const bool *keys = SDL_GetKeyboardState(NULL);
	for (int button = 0; button < MACHINE_BUTTONS; button++)
		if (keys[config->keys[button]])
			buttons |= 1 << button;
	if (!config->gamepad)
		return buttons;
	for (int i = 0; i < pad_count; i++)
	{
		SDL_Gamepad *pad = pads[i];
		if (!pad)
			continue;
		/* the face buttons: by place (a SNES pad's B is the bottom one) or by the labels printed on them */
		static const SDL_GamepadButton faces[4] = {
			SDL_GAMEPAD_BUTTON_SOUTH, SDL_GAMEPAD_BUTTON_EAST, SDL_GAMEPAD_BUTTON_WEST, SDL_GAMEPAD_BUTTON_NORTH
		};
		for (int face = 0; face < 4; face++)
		{
			if (!SDL_GetGamepadButton(pad, faces[face]))
				continue;
			int snes;
			if (config->positional)
			{
				static const int by_place[4] = { MACHINE_B, MACHINE_A, MACHINE_Y, MACHINE_X };
				snes = by_place[face];
			}
			else
			{
				switch (SDL_GetGamepadButtonLabel(pad, faces[face]))
				{
				case SDL_GAMEPAD_BUTTON_LABEL_A: snes = MACHINE_A; break;
				case SDL_GAMEPAD_BUTTON_LABEL_B: snes = MACHINE_B; break;
				case SDL_GAMEPAD_BUTTON_LABEL_X: snes = MACHINE_X; break;
				case SDL_GAMEPAD_BUTTON_LABEL_Y: snes = MACHINE_Y; break;
				default: snes = -1; break;
				}
			}
			if (snes >= 0)
				buttons |= 1 << snes;
		}
		static const struct { SDL_GamepadButton pad; int snes; } others[] = {
			{ SDL_GAMEPAD_BUTTON_DPAD_UP, MACHINE_UP }, { SDL_GAMEPAD_BUTTON_DPAD_DOWN, MACHINE_DOWN },
			{ SDL_GAMEPAD_BUTTON_DPAD_LEFT, MACHINE_LEFT }, { SDL_GAMEPAD_BUTTON_DPAD_RIGHT, MACHINE_RIGHT },
			{ SDL_GAMEPAD_BUTTON_LEFT_SHOULDER, MACHINE_L }, { SDL_GAMEPAD_BUTTON_RIGHT_SHOULDER, MACHINE_R },
			{ SDL_GAMEPAD_BUTTON_START, MACHINE_START }, { SDL_GAMEPAD_BUTTON_BACK, MACHINE_SELECT },
		};
		for (size_t k = 0; k < SDL_arraysize(others); k++)
			if (SDL_GetGamepadButton(pad, others[k].pad))
				buttons |= 1 << others[k].snes;
		const int x = SDL_GetGamepadAxis(pad, SDL_GAMEPAD_AXIS_LEFTX), y = SDL_GetGamepadAxis(pad, SDL_GAMEPAD_AXIS_LEFTY);
		if (x < -config->deadzone)
			buttons |= 1 << MACHINE_LEFT;
		if (x > config->deadzone)
			buttons |= 1 << MACHINE_RIGHT;
		if (y < -config->deadzone)
			buttons |= 1 << MACHINE_UP;
		if (y > config->deadzone)
			buttons |= 1 << MACHINE_DOWN;
	}
	/* (a pad cannot press both ways at once: the game may not expect it) */
	if ((buttons & (1 << MACHINE_LEFT)) && (buttons & (1 << MACHINE_RIGHT)))
		buttons &= ~((1 << MACHINE_LEFT) | (1 << MACHINE_RIGHT));
	if ((buttons & (1 << MACHINE_UP)) && (buttons & (1 << MACHINE_DOWN)))
		buttons &= ~((1 << MACHINE_UP) | (1 << MACHINE_DOWN));
	return buttons;
}

/* where the picture goes in the window: as large as fits, at the aspect asked for */
static SDL_FRect picture_place(SDL_Renderer *renderer, bool aspect_4_3)
{
	int width, height;
	SDL_GetCurrentRenderOutputSize(renderer, &width, &height);
	const float aspect = aspect_4_3 ? 4.0f / 3.0f : 256.0f / 224.0f;
	float w = (float)width, h = w / aspect;
	if (h > (float)height)
	{
		h = (float)height;
		w = h * aspect;
	}
	return (SDL_FRect){ ((float)width - w) / 2, ((float)height - h) / 2, w, h };
}

static void save_battery(const char *path, uint8_t **last, size_t *last_size)
{
	const size_t size = machine_battery(NULL);
	if (!size)
		return;
	uint8_t *data = SDL_malloc(size);
	machine_battery(data);
	if (*last && *last_size == size && !memcmp(*last, data, size))
	{
		SDL_free(data);
		return;
	}
	if (!SDL_SaveFile(path, data, size))
		SDL_Log("cannot write %s: %s", path, SDL_GetError());
	SDL_free(*last);
	*last = data;
	*last_size = size;
}

int main(int argc, char **argv)
{
	if (!SDL_Init(SDL_INIT_VIDEO | SDL_INIT_AUDIO | SDL_INIT_GAMEPAD))
	{
		fprintf(stderr, "SDL: %s\n", SDL_GetError());
		return 1;
	}
	const char *base = SDL_GetBasePath();
	char ini_path[1200], srm_path[1200], rom_path[1200];
	file_beside(ini_path, sizeof(ini_path), base, port_game.short_name, ".ini");
	file_beside(srm_path, sizeof(srm_path), base, port_game.short_name, ".srm");
	PortConfig config;
	port_config_defaults(&config);
	if (!port_config_load(&config, ini_path))
		port_config_save(&config, ini_path);
	const char *leaders_path = NULL;
	const char *rom_argument = NULL, *screenshot_path = NULL, *script_path = NULL, *hashes_path = NULL,
		*record_path = NULL;
	long frame_limit = -1, screenshot_frame = -1;
	bool fast = false;
	shared.blank_low = shared.blank_high = -1;
	for (int i = 1; i < argc; i++)
	{
		if (!strcmp(argv[i], "--frames") && i + 1 < argc)
			frame_limit = strtol(argv[++i], NULL, 0);
		else if (!strcmp(argv[i], "--screenshot") && i + 2 < argc)
		{
			screenshot_frame = strtol(argv[++i], NULL, 0);
			screenshot_path = argv[++i];
		}
		else if (!strcmp(argv[i], "--input") && i + 1 < argc)
			script_path = argv[++i];
		else if (!strcmp(argv[i], "--record") && i + 1 < argc)
			record_path = argv[++i];
		else if (!strcmp(argv[i], "--hashes") && i + 1 < argc)
			hashes_path = argv[++i];
		else if (!strcmp(argv[i], "--blank") && i + 2 < argc)
		{
			shared.blank_low = strtol(argv[++i], NULL, 16);
			shared.blank_high = strtol(argv[++i], NULL, 16);
		}
		else if (!strcmp(argv[i], "--leaders") && i + 1 < argc)
			leaders_path = argv[++i];
		else if (!strcmp(argv[i], "--fast"))
			fast = true;
		else if (argv[i][0] != '-' && !rom_argument)
			rom_argument = argv[i];
		else
		{
			fprintf(stderr, "Usage: %s [ROM] [--frames N] [--screenshot FRAME file.bmp] [--input script.txt] "
				"[--hashes file.txt [--blank LOW HIGH]] [--record script.txt] [--fast]\n", argv[0]);
			SDL_Quit();
			return 1;
		}
	}
	if (rom_argument)
		SDL_strlcpy(rom_path, rom_argument, sizeof(rom_path));
	else if (config.rom[0])
		SDL_strlcpy(rom_path, config.rom, sizeof(rom_path));
	else
		file_beside(rom_path, sizeof(rom_path), base, port_game.rom_name, "");

	char why[1600];
	size_t rom_size;
	uint8_t *rom = load_rom(rom_path, &rom_size, why, sizeof(why));
	if (!rom || !machine_load(rom, rom_size))
	{
		if (rom)
			SDL_snprintf(why, sizeof(why), "The board does not take %s.", rom_path);
		SDL_ShowSimpleMessageBox(SDL_MESSAGEBOX_ERROR, port_game.title, why, NULL);
		fprintf(stderr, "%s\n", why);
		SDL_Quit();
		return 1;
	}
	SDL_free(rom);
	if (leaders_path && !machine_load_leaders(leaders_path))
	{
		fprintf(stderr, "Cannot read %s\n", leaders_path);
		SDL_Quit();
		return 1;
	}
	int press_count = 0;
	Press *presses = NULL;
	if (script_path && !(presses = read_script(script_path, &press_count)))
	{
		fprintf(stderr, "Cannot read %s\n", script_path);
		SDL_Quit();
		return 1;
	}
	FILE *hashes_file = NULL;
	if (hashes_path && !(hashes_file = fopen(hashes_path, "w")))
	{
		fprintf(stderr, "Cannot write %s\n", hashes_path);
		SDL_Quit();
		return 1;
	}
	shared.hashing = hashes_file != NULL;
	/* (a check, replaying a script or writing hashes, starts from a clean cartridge and saves nothing) */
	const bool checking = presses || hashes_file;
	size_t battery_size;
	uint8_t *battery = checking ? NULL : read_file(srm_path, &battery_size);
	if (battery)
	{
		if (!machine_load_battery(battery, battery_size))
			SDL_Log("%s does not fit the cartridge's battery RAM: not loaded", srm_path);
		SDL_free(battery);
	}

	SDL_Window *window = SDL_CreateWindow(port_game.title, 256 * config.scale * (config.aspect_4_3 ? 8 : 7) / 7,
		224 * config.scale, SDL_WINDOW_RESIZABLE | (config.fullscreen ? SDL_WINDOW_FULLSCREEN : 0));
	SDL_Renderer *renderer = window ? SDL_CreateRenderer(window, NULL) : NULL;
	SDL_Texture *texture = renderer ? SDL_CreateTexture(renderer, SDL_PIXELFORMAT_RGBX8888,
		SDL_TEXTUREACCESS_STREAMING, MACHINE_WIDTH, VISIBLE_HEIGHT) : NULL;
	if (!texture)
	{
		fprintf(stderr, "SDL: %s\n", SDL_GetError());
		SDL_Quit();
		return 1;
	}
	SDL_SetRenderVSync(renderer, config.vsync ? 1 : 0);
	SDL_SetTextureScaleMode(texture, config.linear ? SDL_SCALEMODE_LINEAR : SDL_SCALEMODE_NEAREST);
	SDL_HideCursor();

	SDL_AudioStream *audio = NULL;
	if (config.sound && !fast)
	{
		const SDL_AudioSpec spec = { SDL_AUDIO_S16, 2, config.frequency };
		audio = SDL_OpenAudioDeviceStream(SDL_AUDIO_DEVICE_DEFAULT_PLAYBACK, &spec, NULL, NULL);
		if (audio)
			SDL_ResumeAudioStreamDevice(audio);
		else
			SDL_Log("no sound: %s", SDL_GetError());
	}

	SDL_Gamepad *pads[8] = { 0 };
	int pad_count = 0;

	shared.ready = SDL_CreateSemaphore(0);
	shared.go = SDL_CreateSemaphore(0);
	const MachineHost host = { frame_done, NULL, stopped, &shared };
	machine_set_host(&host);
	double samples_owed = 0;
	const double samples_per_frame = (double)config.frequency * FRAME_NS / 1e9;
	shared.samples = (int)samples_per_frame;
	shared.buttons = presses ? script_buttons(presses, press_count, 0) : read_pads(&config, pads, pad_count);
	machine_set_buttons(1, shared.buttons);
	FILE *record_file = record_path ? fopen(record_path, "w") : NULL;
	if (record_path && !record_file)
		fprintf(stderr, "cannot write %s\n", record_path);
	uint16_t recorded = shared.buttons;
	if (record_file)
		record_press(record_file, 0, recorded);
	/* (the game's C nests deep: a large stack) */
	const SDL_PropertiesID thread_properties = SDL_CreateProperties();
	SDL_SetPointerProperty(thread_properties, SDL_PROP_THREAD_CREATE_ENTRY_FUNCTION_POINTER, (void *)game_thread);
	SDL_SetStringProperty(thread_properties, SDL_PROP_THREAD_CREATE_NAME_STRING, "game");
	SDL_SetNumberProperty(thread_properties, SDL_PROP_THREAD_CREATE_STACKSIZE_NUMBER, 16 * 1024 * 1024);
	SDL_Thread *thread = SDL_CreateThreadWithProperties(thread_properties);
	SDL_DestroyProperties(thread_properties);

	uint8_t *battery_last = NULL;
	size_t battery_last_size = 0;
	Uint64 next = SDL_GetTicksNS(), saved = SDL_GetTicks();
	long frame = 0;
	bool running = true;
	while (running)
	{
		SDL_Event event;
		while (SDL_PollEvent(&event))
		{
			if (event.type == SDL_EVENT_QUIT)
				running = false;
			else if (event.type == SDL_EVENT_KEY_DOWN && !event.key.repeat)
			{
				if ((int)event.key.scancode == config.quit_key)
					running = false;
				else if ((int)event.key.scancode == config.fullscreen_key
					|| (event.key.scancode == SDL_SCANCODE_RETURN && (event.key.mod & SDL_KMOD_ALT)))
				{
					config.fullscreen = !config.fullscreen;
					SDL_SetWindowFullscreen(window, config.fullscreen);
				}
			}
			else if (event.type == SDL_EVENT_GAMEPAD_ADDED && pad_count < (int)SDL_arraysize(pads))
				pads[pad_count++] = SDL_OpenGamepad(event.gdevice.which);
			else if (event.type == SDL_EVENT_GAMEPAD_REMOVED)
				for (int i = 0; i < pad_count; i++)
					if (pads[i] && SDL_GetGamepadID(pads[i]) == event.gdevice.which)
					{
						SDL_CloseGamepad(pads[i]);
						pads[i] = NULL;
					}
		}
		if (!running)
			break;

		SDL_WaitSemaphore(shared.ready);            /* the frame the game just ran */
		if (shared.stopped)
		{
			SDL_snprintf(why, sizeof(why), "The game stopped: %s at %06X.", shared.stopped, shared.stopped_at);
			SDL_ShowSimpleMessageBox(SDL_MESSAGEBOX_ERROR, port_game.title, why, window);
			fprintf(stderr, "%s\n", why);
			break;
		}
		void *texels;
		int pitch;
		if (SDL_LockTexture(texture, NULL, &texels, &pitch))
		{
			for (int row = 0; row < VISIBLE_HEIGHT; row++)
				memcpy((uint8_t *)texels + row * pitch, shared.pixels + (VISIBLE_TOP + row) * MACHINE_WIDTH * 4,
					MACHINE_WIDTH * 4);
			SDL_UnlockTexture(texture);
		}
		if (hashes_file)
			fprintf(hashes_file, "%ld %016llx %016llx %016llx %016llx %016llx %016llx\n", frame,
				(unsigned long long)shared.hashes[0], (unsigned long long)shared.hashes[1],
				(unsigned long long)shared.hashes[2], (unsigned long long)shared.hashes[3],
				(unsigned long long)shared.hashes[4], (unsigned long long)shared.hashes[5]);
		frame++;
		if (frame == screenshot_frame)
		{
			SDL_Surface *picture = SDL_CreateSurfaceFrom(MACHINE_WIDTH, VISIBLE_HEIGHT, SDL_PIXELFORMAT_RGBX8888,
				shared.pixels + VISIBLE_TOP * MACHINE_WIDTH * 4, MACHINE_WIDTH * 4);
			if (!picture || !SDL_SaveBMP(picture, screenshot_path))
				SDL_Log("cannot save %s: %s", screenshot_path, SDL_GetError());
			SDL_DestroySurface(picture);
		}
		if (frame == frame_limit)
			running = false;
		const int samples = shared.samples;
		if (audio)
			SDL_PutAudioStreamData(audio, shared.sound, samples * 4);

		/* the next frame: its pads and how much sound it makes, then it runs while this one shows */
		samples_owed += samples_per_frame - samples;
		shared.samples = (int)(samples_per_frame + samples_owed);
		if (shared.samples > MAX_SAMPLES)
			shared.samples = MAX_SAMPLES;
		shared.buttons = presses ? script_buttons(presses, press_count, frame) : read_pads(&config, pads, pad_count);
		if (record_file && shared.buttons != recorded)
			record_press(record_file, frame, recorded = shared.buttons);
		SDL_SignalSemaphore(shared.go);

		SDL_SetRenderDrawColor(renderer, 0, 0, 0, 255);
		SDL_RenderClear(renderer);
		const SDL_FRect place = picture_place(renderer, config.aspect_4_3);
		SDL_RenderTexture(renderer, texture, NULL, &place);
		SDL_RenderPresent(renderer);

		/* the pace: the sound's queue, or the clock */
		if (fast)
			;
		else if (audio)
		{
			const int limit = (int)(samples_per_frame * config.latency_frames) * 4;
			while (SDL_GetAudioStreamQueued(audio) > limit)
				SDL_DelayNS(500000);
		}
		else
		{
			next += FRAME_NS;
			const Uint64 now = SDL_GetTicksNS();
			if (next > now)
				SDL_DelayPrecise(next - now);
			else
				next = now;
		}
		if (!checking && SDL_GetTicks() - saved > 5000)
		{
			save_battery(srm_path, &battery_last, &battery_last_size);
			saved = SDL_GetTicks();
		}
	}

	/* the game's thread waits at its frame's end (or has stopped): let it jump out */
	SDL_SetAtomicInt(&shared.quit, 1);
	SDL_SignalSemaphore(shared.go);
	SDL_WaitThread(thread, NULL);
	if (!checking)
		save_battery(srm_path, &battery_last, &battery_last_size);
	SDL_free(battery_last);
	SDL_free(presses);
	if (hashes_file)
		fclose(hashes_file);
	if (record_file)
		fclose(record_file);
	for (int i = 0; i < pad_count; i++)
		if (pads[i])
			SDL_CloseGamepad(pads[i]);
	SDL_DestroyAudioStream(audio);
	SDL_DestroyTexture(texture);
	SDL_DestroyRenderer(renderer);
	SDL_DestroyWindow(window);
	SDL_Quit();
	return 0;
}
