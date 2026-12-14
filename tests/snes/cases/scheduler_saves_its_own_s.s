; quirk: a cooperative scheduler that saves its own S at a fixed address (TSC, STA) before it loads a thread's
; quirk: (LDA slot,X; TCS), each yield giving the scheduler's S back from there (LDA, TCS): that address is the
; quirk: scheduler's, not a thread's; the yield saves S with a REP between (TSC; REP #$20; STA slot,X), and the
; quirk: resume sets the index width before its pulls (REP #$10; PLY; PLP; RTS); the scheduler is C, and takes its
; quirk: S back after the switch as it was before it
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
