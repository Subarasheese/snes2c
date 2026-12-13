; quirk: a cooperative scheduler: each thread runs on a stack of its own, started by loading its first S (LDA, TCS)
; quirk: and jumping to its code, resumed by loading the S it saved (LDA slot, TCS, PLP, RTS); a thread leaves by a
; quirk: yield that saves S (PHP, TSC, STA slot) and goes back to the scheduler's own stack
; frames: 120
; expect-c: thread_yield\(

THREAD_S    equ WORK+$20        ; each thread's saved S (X: 0, 2)
THREAD_GO   equ WORK+$24        ; nonzero once the thread has started
CURRENT     equ WORK+$28        ; the running thread's index, times two
COUNT_0     equ WORK+$30
COUNT_1     equ WORK+$32
FRAME_S     equ $1FFD           ; S in case_frame, called from the skeleton's loop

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
        lda first_s,x
        tcs
        jmp (thread_code,x)
resume_thread:
        lda THREAD_S,x
        tcs
        plp
        rts

scheduler_back:
        ldx CURRENT
        inx
        inx
        cpx #$0004
        bne next_thread
        sep #$20
        .a8
        rts

yield:
        .a16
        php
        ldx CURRENT
        tsc
        sta THREAD_S,x
        ldx #FRAME_S
        txs
        jmp scheduler_back

first_s:
        dw $1F7F, $1FBF
thread_code:
        dw thread_0, thread_1

thread_0:
        inc COUNT_0
        lda COUNT_0
        clc
        adc STATE
        sta STATE
        jsr yield
        bra thread_0

thread_1:
        lda COUNT_1
        clc
        adc #$0003
        sta COUNT_1
        jsr yield
        lda STATE
        eor COUNT_1
        sta STATE
        jsr yield
        bra thread_1
