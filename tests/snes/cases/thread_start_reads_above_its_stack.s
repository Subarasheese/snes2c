; quirk: a thread's first code calls a routine that reads the bytes just above the S the thread starts with (LDA 3,S
; quirk: inside a JSR): what the thread's own return address would be, which it never has. The C hands those bytes
; quirk: on from the function the runtime enters the thread with, so the runtime has to give it them, from the
; quirk: board's stack
; frames: 120
; expect-c: thread_yield\(
; forbid-c: core_call\(

SCHED_S     equ WORK+$10        ; the scheduler's own S while a thread runs
THREAD_S    equ WORK+$20        ; each thread's saved S (X: 0, 2)
THREAD_GO   equ WORK+$24        ; nonzero once the thread has started
CURRENT     equ WORK+$28        ; the running thread's index, times two
COUNT_0     equ WORK+$30
COUNT_1     equ WORK+$32

case_init:
        rep #$20
        .a16
        lda #$5A3C              ; (above thread 0's first S: what its first code's callee reads)
        sta $1F80
        sep #$20
        .a8
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        ldx #$0000
next_thread:
        stx CURRENT
        lda THREAD_GO,x
        bne resume_thread
        inc a
        sta THREAD_GO,x
        php
        phb
        tsc
        sta SCHED_S
        lda first_s,x
        tcs
        jmp (thread_code,x)
resume_thread:
        php
        phb
        tsc
        sta SCHED_S
        lda THREAD_S,x
        tcs
        rep #$10
        ply
        pla
        plp
        rts

scheduler_back:
        .a16
        .i16
        ldx CURRENT
        inx
        inx
        cpx #$0004
        bne next_thread
        sep #$20
        .a8
        rts

yield:                          ; called with 8-bit A, 16-bit X; A comes back as it was
        .a8
        .i16
        php
        rep #$30
        .a16
        pha
        phy
        sep #$20
        .a8
        ldx CURRENT
        tsc
        rep #$20
        .a16
        sta THREAD_S,x
        lda SCHED_S
        tcs
        plb
        plp
        jmp scheduler_back

first_s:
        dw $1F7F, $1FBF
thread_code:
        dw thread_0, thread_1

thread_0:
        .a16
        .i16
        jsr peek
        lda #$1100
        sep #$20
        .a8
        lda #$01
        jsr yield
        jsr use_b
        rep #$20
        .a16
        bra thread_0

thread_1:
        .a16
        .i16
        lda f:FRAMES
        xba
        sep #$20
        .a8
        lda #$02
        jsr yield
        jsr use_b
        lda #$03
        jsr yield
        jsr use_b
        rep #$20
        .a16
        bra thread_1

use_b:                          ; B into the checksum, with 8-bit A
        .a8
        .i16
        xba
        clc
        adc STATE
        sta STATE
        xba
        eor STATE+1
        sta STATE+1
        rts

peek:                           ; the two bytes above thread 0's first S into the checksum
        .a16
        .i16
        lda 3,s
        clc
        adc STATE
        sta STATE
        rts
