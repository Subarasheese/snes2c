# The SNES port toolkit: a game's readable C as a native program (SDL3: window, sound, keyboard, gamepads).
# A game's port/CMakeLists.txt sets SNES_TO_C_ROOT and calls
#
#     snes_port(<target> C_DIR <the game's generated C> GAME <its game.c, a PortGame>)
#
# The generated C (tools/core/snes/decompile_65816.py --out) is not in git: generate it first.
# The ROM is not part of the program: the player gives their own (port_main.c).

set(SNES_PORT_DIR ${CMAKE_CURRENT_LIST_DIR})
set(SNES_RUNTIME_DIR ${SNES_TO_C_ROOT}/tools/core/snes/runtime)
set(SNES_LAKESNES_DIR ${SNES_TO_C_ROOT}/tools/core/snes/reference/lakesnes)

find_package(SDL3 REQUIRED CONFIG)

# the board: LakeSnes's PPU, APU, DMA and timers (MIT), and its 65816 core for code the C does not hold
if(NOT TARGET snes_board)
	file(GLOB SNES_LAKESNES_SOURCES ${SNES_LAKESNES_DIR}/*.c)
	add_library(snes_board STATIC ${SNES_LAKESNES_SOURCES})
	target_include_directories(snes_board PUBLIC ${SNES_LAKESNES_DIR})
	if(NOT MSVC)
		target_compile_options(snes_board PRIVATE -w)
		target_link_libraries(snes_board PUBLIC m)
	endif()
endif()

function(snes_port target)
	cmake_parse_arguments(PORT "" "C_DIR;GAME" "" ${ARGN})
	if(NOT EXISTS ${PORT_C_DIR}/game.h)
		message(FATAL_ERROR "${PORT_C_DIR} holds no generated C: run tools/core/snes/decompile_65816.py first")
	endif()
	# the C one reads holds no timing: each NAME.timing beside it has it, and the C built is the two merged
	# (tools/core/snes/timing_sidecar.py), again whenever either changes
	file(GLOB_RECURSE port_inputs ${PORT_C_DIR}/*.c ${PORT_C_DIR}/*.h ${PORT_C_DIR}/*.timing)
	set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${port_inputs})
	find_package(Python3 REQUIRED COMPONENTS Interpreter)
	set(merged_dir ${CMAKE_CURRENT_BINARY_DIR}/${target}_merged_c)
	execute_process(COMMAND ${Python3_EXECUTABLE} ${SNES_TO_C_ROOT}/tools/core/snes/timing_sidecar.py merge ${PORT_C_DIR}
	                        ${merged_dir} RESULT_VARIABLE merge_result)
	if(NOT merge_result EQUAL 0)
		message(FATAL_ERROR "the timing of ${PORT_C_DIR} does not merge (timing_sidecar.py)")
	endif()
	set(PORT_C_DIR ${merged_dir})
	file(GLOB_RECURSE game_sources ${PORT_C_DIR}/*.c)
	# the game's C: machine-written, large; its warnings are the decompiler's to fix, not the port's
	add_library(${target}_c STATIC ${game_sources})
	target_include_directories(${target}_c PUBLIC ${PORT_C_DIR} ${SNES_RUNTIME_DIR})
	target_link_libraries(${target}_c PUBLIC snes_board)
	if(NOT MSVC)
		target_compile_options(${target}_c PRIVATE -w -fwrapv)
	endif()

	add_executable(${target} WIN32
		${SNES_PORT_DIR}/src/port_main.c
		${SNES_PORT_DIR}/src/port_config.c
		${SNES_RUNTIME_DIR}/snes_machine.c
		${PORT_GAME})
	target_include_directories(${target} PRIVATE ${SNES_PORT_DIR}/src ${SNES_RUNTIME_DIR})
	target_link_libraries(${target} PRIVATE ${target}_c snes_board SDL3::SDL3)
	set_target_properties(${target} PROPERTIES C_STANDARD 11 C_EXTENSIONS ON)
	if(WIN32)
		# SDL3.dll beside the program
		add_custom_command(TARGET ${target} POST_BUILD COMMAND ${CMAKE_COMMAND} -E copy_if_different
			$<TARGET_FILE:SDL3::SDL3> $<TARGET_FILE_DIR:${target}>)
	endif()
endfunction()
