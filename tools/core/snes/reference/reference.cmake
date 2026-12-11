# The SNES's reference tools, built only for development, never into a game.
# Included from a game's CMakeLists.txt with SNES_REFERENCE set to this folder.

# MAME's 65C816 disassembler, the one w65816/disassembler.py is compared with (compare_65816_with_mame.py)
add_executable(oracle_g65816
	${SNES_REFERENCE}/oracle_g65816.cpp
	${SNES_REFERENCE}/mame/g65816/g65816ds.cpp)
target_include_directories(oracle_g65816 PRIVATE ${SNES_REFERENCE}/stub ${SNES_REFERENCE}/mame/g65816)
target_compile_features(oracle_g65816 PRIVATE cxx_std_17)

# The reference: the original game on LakeSnes (lakesnes/, MIT), with per-frame hashes and traces (snesref.c)
file(GLOB SNES_LAKESNES_SOURCES ${SNES_REFERENCE}/lakesnes/*.c)
# (the board and the lazy model are the runtime's snes_machine.c, the file a port runs: here without a game's C)
add_executable(snesref ${SNES_REFERENCE}/snesref.c ${SNES_REFERENCE}/../runtime/snes_machine.c ${SNES_LAKESNES_SOURCES})
target_include_directories(snesref PRIVATE ${SNES_REFERENCE}/lakesnes ${SNES_REFERENCE}/../runtime)
target_compile_definitions(snesref PRIVATE SNES_BOARD_ONLY)
if(NOT MSVC)
	target_link_libraries(snesref PRIVATE m)
endif()

# The lift's oracle: one instruction at a time on LakeSnes's 65816 core (compare_65816_lift.py)
add_executable(oracle_65816_step ${SNES_REFERENCE}/oracle_65816_step.c ${SNES_REFERENCE}/lakesnes/cpu.c
	${SNES_REFERENCE}/lakesnes/statehandler.c)
target_include_directories(oracle_65816_step PRIVATE ${SNES_REFERENCE}/lakesnes)

# The reference running a game's translated C (snes/translate_65816.py, written to SNES_TRANSLATED_DIR) instead of
# its core: its hashes must equal snesref's
if(DEFINED SNES_TRANSLATED_DIR)
	file(GLOB SNES_TRANSLATED_SOURCES ${SNES_TRANSLATED_DIR}/*.c)
	add_executable(snes_translated ${SNES_REFERENCE}/snesref.c ${SNES_REFERENCE}/../runtime/snes_machine.c
		${SNES_LAKESNES_SOURCES} ${SNES_TRANSLATED_SOURCES})
	target_include_directories(snes_translated PRIVATE ${SNES_REFERENCE}/lakesnes ${SNES_REFERENCE}/../runtime)
	target_compile_definitions(snes_translated PRIVATE SNES_TRANSLATED SNES_BOARD_ONLY)
	if(NOT MSVC)
		target_link_libraries(snes_translated PRIVATE m)
	endif()
endif()
