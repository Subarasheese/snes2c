; quirk: a cooperative scheduler whose code is also reached in a mirror bank of the ROM (JML to bank $04, the same
; quirk: bytes as bank $00 in a 128 KB ROM, on a path the run never takes): the scheduler's resume is then found at
; quirk: two addresses, the same code, and a yield goes on in one of them; the threads stay C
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
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        ldx #$0000
        lda f:FRAMES
        cmp #$FFFF              ; (never in the run: the frame count does not get there)
        bne next_thread
        jml next_thread+$040000 ; (the scheduler's bytes in bank $04, a mirror of bank $00)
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

yield:                          ; called with A and X of 16 bits
        .a16
        .i16
        php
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
        inc COUNT_0
        lda COUNT_0
        clc
        adc STATE
        sta STATE
        jsr yield
        bra thread_0

thread_1:
        .a16
        .i16
        ldy COUNT_1
        iny
        iny
        iny
        sty COUNT_1
        jsr yield
        tya
        eor STATE
        sta STATE
        jsr yield
        bra thread_1
